from django import forms
from django.conf import settings
from django.db import models
from django.db.models import Prefetch
from django.contrib.auth import get_user_model
from django.shortcuts import redirect
from django.utils.html import strip_tags
from html import unescape
from django.utils.text import slugify
from django.utils import timezone
from django.shortcuts import render
from modelcluster.contrib.taggit import ClusterTaggableManager
from taggit.models import TaggedItemBase, Tag
from wagtail.models import Page, Orderable
from wagtail.fields import StreamField
from wagtail.blocks import RichTextBlock
from wagtail.snippets.models import register_snippet
from wagtail.admin.panels import FieldPanel, InlinePanel, MultiFieldPanel, FieldRowPanel
from wagtail.images import get_image_model
from modelcluster.fields import ParentalKey, ParentalManyToManyField
from modelcluster.models import ClusterableModel
from wagtailmarkdown.blocks import MarkdownBlock
import logging
import re
import requests

from .mixins import QuizMixin

logger = logging.getLogger(__name__)

User = get_user_model()

# Curated display order for the "Type of Course" category tags; anything not
# listed sorts alphabetically after these.
CATEGORY_TAG_ORDER = ["Fundamentals", "Lecture", "Tutorial"]


def sort_tags_by_importance(tags):
    """Sort category tag names by curated importance, unknown tags last."""
    rank_map = {word: i for i, word in enumerate(CATEGORY_TAG_ORDER)}
    return sorted(tags, key=lambda name: (rank_map.get(name, len(rank_map)), name))


@register_snippet
class TagSnippet(Tag):
    class Meta:
        proxy = True
        verbose_name = "Tag"
        verbose_name_plural = "Tags"


@register_snippet
class Role(models.Model):
    name = models.CharField(max_length=100, unique=True)

    def __str__(self):
        return self.name


class InstructorsOrderable(Orderable):
    """This allows selection of one or more instructors for a course."""

    page = ParentalKey("courses.CoursePage", related_name="course_instructors")
    instructor = models.ForeignKey(
        "courses.Instructor", related_name="instructor_course", on_delete=models.CASCADE
    )

    panels = [
        FieldPanel("instructor"),
    ]


@register_snippet
class Instructor(models.Model):
    name = models.CharField(max_length=255)
    tagline = models.CharField(max_length=255, blank=True)
    bio = models.TextField()
    image = models.ForeignKey(
        get_image_model(),
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    social_links = models.JSONField(default=list, blank=True)
    active = models.BooleanField(default=False)
    role = models.ForeignKey("Role", on_delete=models.SET_NULL, null=True, blank=True)

    panels = [
        MultiFieldPanel(
            [
                FieldPanel("name"),
                FieldPanel("role"),
                FieldPanel("image"),
            ],
            heading="Name and Role",
        ),
        MultiFieldPanel(
            [
                FieldPanel("tagline"),
                FieldPanel("bio"),
            ]
        ),
        MultiFieldPanel(
            [
                FieldPanel("social_links"),
            ],
            heading="Links",
        ),
    ]

    def __str__(self):
        return self.name


class CourseCategoryTag(TaggedItemBase):
    content_object = ParentalKey(
        "courses.CoursePage",
        related_name="course_categories",
        on_delete=models.CASCADE,
    )


@register_snippet
class Topic(models.Model):
    """Controlled, admin-managed vocabulary of course topics (e.g. Programming,
    Cartography, DEI). Distinct from the free-form category tags used for
    'Type of Course' (Fundamentals/Lecture/Tutorial)."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(
        max_length=100,
        unique=True,
        blank=True,
        help_text="Stable identifier used for filtering. Auto-filled from the name if left blank.",
    )
    sort_order = models.PositiveIntegerField(
        default=0, help_text="Lower numbers appear first in the topic filter."
    )

    panels = [
        FieldPanel("name"),
        FieldPanel("slug"),
        FieldPanel("sort_order"),
    ]

    class Meta:
        ordering = ["sort_order", "name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.name


def build_courses_listing_context(courses_index, user):
    """Shared context for the course-grid partial (``partials/courses.html``),
    used by both the courses index page and the home page.

    Returns ``courses`` (each annotated with a ``completed`` flag for
    authenticated users), ``all_tags`` (curated order) and ``all_topics``.
    """
    courses_query = (
        courses_index.get_children()
        .live()
        .specific()
        .prefetch_related(
            "tags",
            "topics",
            "course_instructors__instructor",
            "course_instructors__instructor__image",
            "image",  # Prefetch course images
        )
    )

    # Add progress prefetch for authenticated users
    if user.is_authenticated:
        progress_queryset = CourseProgress.objects.filter(user=user)
        courses_query = courses_query.prefetch_related(
            Prefetch(
                "courseprogress_set",
                queryset=progress_queryset,
                to_attr="progress",
            )
        )

    # Evaluate queryset ONCE into a list
    courses = list(courses_query)

    # Collect tags and set completed flag - data already loaded
    tags = set()
    for course in courses:
        for tag in course.tags.all():
            tags.add(str(tag))
        if user.is_authenticated:
            progress = course.progress[0] if course.progress else None
            course.completed = progress.completed if progress else False

    return {
        "courses": courses,
        "all_tags": sort_tags_by_importance(tags),
        # Controlled topic vocabulary for the "Topic of Interest" filter
        "all_topics": Topic.objects.all(),
    }


class CoursesIndexPage(Page):
    subpage_types = ["CoursePage"]
    max_count = 1  # optional

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request)
        context.update(build_courses_listing_context(self, request.user))
        return context


class CourseMaterial(Orderable):
    page = ParentalKey(
        "courses.CoursePage", related_name="materials", on_delete=models.CASCADE
    )
    title = models.CharField(max_length=255)
    file = models.FileField(upload_to="course_materials/", blank=True, null=True)

    panels = [
        FieldPanel("title"),
        FieldPanel("file"),
    ]

    def __str__(self):
        return self.title


class ChapterMaterial(Orderable):
    page = ParentalKey(
        "courses.ChapterPage", related_name="materials", on_delete=models.CASCADE
    )
    title = models.CharField(max_length=255)
    file = models.FileField(upload_to="course_materials/", blank=True, null=True)

    panels = [
        FieldPanel("title"),
        FieldPanel("file"),
    ]

    def __str__(self):
        return self.title


class SegmentMaterial(Orderable):
    page = ParentalKey(
        "courses.SegmentPage", related_name="materials", on_delete=models.CASCADE
    )
    title = models.CharField(max_length=255)
    file = models.FileField(upload_to="course_materials/", blank=True, null=True)

    panels = [
        FieldPanel("title"),
        FieldPanel("file"),
    ]

    def __str__(self):
        return self.title


class CoursePage(Page):
    """Instructors are linked via InstructorsOrderable model to implement many to one."""

    duration = models.DurationField(blank=True, null=True)
    duration_seconds = models.PositiveIntegerField(blank=True, null=True)
    updated_on = models.DateTimeField(blank=True, null=True)

    # Coming Soon feature
    coming_soon = models.TextField(
        blank=True,
        null=True,
        help_text="If set, this course is marked as 'Coming Soon'. Enter estimated release date (e.g., 'Spring 2026', 'March 2026'). Leave empty to make course publicly available."
    )
    allowed_emails = models.TextField(
        blank=True,
        null=True,
        help_text="Comma-separated list of email addresses allowed to access this course while it's coming soon. Staff and superusers always have access."
    )

    content = StreamField(
        [
            ("rich_text", RichTextBlock()),
            ("markdown", MarkdownBlock()),
        ],
        use_json_field=True,
        blank=True,
        null=True,
    )
    image = models.ForeignKey(
        get_image_model(),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    tags = ClusterTaggableManager(through=CourseCategoryTag, blank=True)
    topics = ParentalManyToManyField(
        "courses.Topic", blank=True, related_name="courses"
    )
    zero_indexed_video_segments = models.BooleanField(
        default=False,
        help_text="Enable if this course's instructor numbers segments in their recorded video starting at 0 (e.g. video shows 5.0, 5.1, 5.2...). When enabled, the site's segment numbers are shifted to match.",
    )

    content_panels = Page.content_panels + [
        FieldRowPanel(
            [
                FieldPanel("image"),
                FieldPanel("duration_seconds", help_text="duration in seconds"),
                FieldPanel("updated_on"),
            ]
        ),
        FieldPanel("content"),
        MultiFieldPanel(
            [
                FieldPanel("coming_soon"),
                FieldPanel("allowed_emails"),
            ],
            heading="Coming Soon Settings",
        ),
        FieldPanel("zero_indexed_video_segments"),
        MultiFieldPanel(
            [
                InlinePanel("materials", label="Materials"),
            ],
            heading="Course Materials",
        ),
        MultiFieldPanel(
            [
                InlinePanel(
                    "course_instructors", label="Instructors", min_num=1, max_num=5
                ),
            ],
            heading="Instructors",
        ),
        FieldPanel("tags"),
        FieldPanel("topics", widget=forms.CheckboxSelectMultiple),
    ]

    parent_page_types = ["CoursesIndexPage"]
    subpage_types = ["ChapterPage"]
    admin_default_ordering = "ord"

    @property
    def sorted_tags(self):
        # Relies on the prefetched 'tags' so no extra query per card.
        return sort_tags_by_importance({str(tag) for tag in self.tags.all()})

    @property
    def sorted_topics(self):
        # Topic Meta already orders by (sort_order, name); relies on the
        # prefetched 'topics' so no extra query per card.
        return list(self.topics.all())

    @property
    def formatted_duration(self):
        if not self.duration_seconds:
            return None

        # Round to nearest 30 minutes
        steps = 30
        interval = steps * 60
        rounded_seconds = interval * round(self.duration_seconds / interval)
        
        # Calculate hours and minutes
        hours = rounded_seconds // 3600
        minutes = (rounded_seconds % 3600) // 60

        # Build string like 2h, 1h30, or 30min
        text = ""
        if hours > 0:
            text += f"{hours}h"
        if minutes > 0:
            text += f"{minutes}"
            if not hours > 0:
                text += "min"
            
        return text

    def save(self, *args, **kwargs):
        # update slug to match title whenever it is changed
        self.slug = slugify(self.title)

        return super().save(*args, **kwargs)

    def get_all_materials(self):
        # 1. Course-level materials
        materials = list(self.materials.all())

        # 2. Chapter-level and segment-level materials
        chapters = self.get_children().type(ChapterPage).live().specific()

        for chapter in chapters:
            # Chapter materials
            materials.extend(chapter.materials.all())

            # Segment materials
            segments = chapter.get_children().type(SegmentPage).live().specific()
            for segment in segments:
                materials.extend(segment.materials.all())

        # 3. Remove duplicates while keeping order
        seen = set()
        deduped = []
        for mat in materials:
            if mat.id not in seen:
                deduped.append(mat)
                seen.add(mat.id)

        return deduped

    def user_has_access(self, user):
        """Check if a user has access to this coming soon course."""
        # If course is not coming soon, everyone has access
        if not self.coming_soon:
            return True

        # Staff and superusers always have access
        if user.is_authenticated and (user.is_staff or user.is_superuser):
            return True

        # Check if user's email is in the allowed list
        if user.is_authenticated and self.allowed_emails:
            allowed_list = [email.strip().lower() for email in self.allowed_emails.split(',') if email.strip()]
            if user.email.lower() in allowed_list:
                return True

        # No access
        return False

    @property
    def meta_description(self):
        """Plain-text course description for meta/Open Graph tags."""
        if self.search_description:
            return self.search_description
        if not self.content:
            return ""
        # Swap line breaks and block endings for spaces, so words don't merge
        html = re.sub(r"<br\s*/?>|</(p|li|h\d|blockquote|pre|div)>", " ", str(self.content))
        text = unescape(strip_tags(html))  # &amp; -> &, the template re-escapes it
        return " ".join(text.split())  # collapse whitespace

    # Redirect to first segment of first chapter
    def serve(self, request):
        # Check coming soon access restrictions
        if not self.user_has_access(request.user):
            return render(request, 'courses/coming_soon.html', {
                'page': self,
                'course': self,
                'estimated_release': self.coming_soon,
            }, status=403)
        first_ch = self.get_children().type(ChapterPage).live().first()
        if first_ch:
            first_seg = first_ch.get_children().type(SegmentPage).live().first()
            if first_seg:
                return redirect(first_seg.url)

        # If no segments/chapters, fall back to normal view
        return super().serve(request)

    # Resolve URL to first segment of first chapter (that way no one ends up on the course page)
    # This "becomes" the url for the course
    def get_url(self, request=None, *args, **kwargs):
        # Get the first chapter
        first_ch = self.get_children().type(ChapterPage).live().specific().first()
        if not first_ch:
            return super().get_url(request, *args, **kwargs)

        # Get the first segment
        first_seg = first_ch.get_children().type(SegmentPage).live().specific().first()
        if not first_seg:
            return super().get_url(request, *args, **kwargs)

        # Return the segment URL instead
        return first_seg.get_url(request, *args, **kwargs)

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)

        # Needed for templates that expect 'course'
        context["course"] = self

        # Course-level materials
        context["course_materials"] = self.materials.all()

        return context


class ChapterPage(Page):
    is_intro = models.BooleanField(
        default=False,
        help_text="Intro chapters are not numbered in the chapter list.",
    )
    content = StreamField(
        [
            ("rich_text", RichTextBlock()),
            ("markdown", MarkdownBlock()),
        ],
        use_json_field=True,
        blank=True,
        null=True,
    )

    content_panels = Page.content_panels + [
        FieldPanel("is_intro"),
        FieldPanel("content"),
        MultiFieldPanel(
            [
                InlinePanel("materials", label="Materials"),
            ],
            heading="Chapter Materials",
        ),
    ]

    parent_page_types = ["CoursePage"]
    subpage_types = ["SegmentPage"]
    admin_default_ordering = "ord"

    def save(self, *args, **kwargs):
        # update slug to match title whenever it is changed
        self.slug = slugify(self.title)

        return super().save(*args, **kwargs)

    def serve(self, request):
        # Check parent course's coming soon restrictions
        course = self.get_parent().specific
        if hasattr(course, 'user_has_access') and not course.user_has_access(request.user):
            return render(request, 'courses/coming_soon.html', {
                'page': self,
                'course': course,
                'estimated_release': course.coming_soon,
            }, status=403)

        return super().serve(request)

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)

        course = self.get_parent()
        course = course.specific if hasattr(course, "specific") else None
        context["course"] = course

        # Segments in this chapter (preloaded to avoid query in template)
        context["segments"] = self.get_children().live().specific()

        # Chapter materials
        context["chapter_materials"] = self.materials.all()

        # Course materials with EmptyQuerySet fallback
        context["course_materials"] = (
            course.materials.all()
            if course and hasattr(course, "materials")
            else CourseMaterial.objects.none()
        )

        return context


def _vtt_timestamp_to_mmss(ts):
    """Convert a WebVTT timestamp ("HH:MM:SS.mmm" or "MM:SS.mmm") to "MM:SS"."""
    parts = ts.strip().split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    else:
        hours, minutes, seconds = "0", parts[0], parts[1]
    total_seconds = int(hours) * 3600 + int(minutes) * 60 + int(float(seconds))
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


def _vtt_to_cues(vtt_content):
    """Parse WebVTT text into a flat list of {"timestamp": "MM:SS", "text": "..."} cues."""
    cues = []
    timestamp = None
    text_lines = []
    skipping_block = False

    def _flush():
        if timestamp is not None and text_lines:
            text = " ".join(text_lines).strip()
            if text:
                cues.append({"timestamp": timestamp, "text": text})

    for raw_line in vtt_content.splitlines():
        line = raw_line.strip()

        if not line:
            _flush()
            timestamp = None
            text_lines = []
            skipping_block = False
            continue

        if skipping_block:
            continue

        if line.upper().startswith("WEBVTT"):
            continue

        if line.upper().startswith(("NOTE", "STYLE", "REGION")):
            skipping_block = True
            continue

        if "-->" in line:
            start = line.split("-->")[0].strip()
            timestamp = _vtt_timestamp_to_mmss(start)
            text_lines = []
            continue

        if timestamp is None:
            # cue-index line, or stray content before the first timing line
            continue

        text_lines.append(re.sub(r"<[^>]+>", "", line))

    _flush()
    return cues


# Words that end in a period but don't end a sentence -- we don't want to break
# a paragraph in the middle of "Dr. Snow" or "e.g. this one".
_ABBREVIATIONS = {
    "dr.", "mr.", "mrs.", "ms.", "prof.", "sr.", "jr.", "st.",
    "vs.", "etc.", "e.g.", "i.e.", "no.", "fig.", "al.", "approx.",
}
_SENTENCE_END = (".", "?", "!", "…")

# How many sentences to bundle into each transcript paragraph. Three seems to be
# the sweet spot between having good cadence for timestamps to click on and
# shorter cues you'd expect to see in a video transcript.
_SENTENCES_PER_PARAGRAPH = 3


def _is_abbreviation(token):
    """Is this period-ending word a false alarm rather than a real sentence end?

    Catches the common abbreviations above and single-letter initials like "J."
    so names such as "J. Snow" stay in one piece.
    """
    low = token.lower()
    if low in _ABBREVIATIONS:
        return True
    return len(low) == 2 and low[0].isalpha() and low[1] == "."


def _cues_to_sentences(cues):
    """Rebuild whole sentences out of the caption cues.

    Vimeo's auto-captions are chopped into ~5-second lines with no regard for
    where sentences start or end, so we can't trust the cue boundaries. Instead
    we glue all the words back together and re-split on ".", "?", "!" or "...".
    Each sentence remembers the timestamp of the cue its first word came from,
    so it still works as a "jump to this point in the video" anchor.

    If the captions have no punctuation at all, you just get one long span back.
    """
    sentences = []
    words = []
    start_ts = None

    def _flush():
        if words:
            sentences.append({"timestamp": start_ts, "text": " ".join(words)})

    for cue in cues:
        ts = cue.get("timestamp")
        for word in cue.get("text", "").split():
            if not words:
                start_ts = ts
            words.append(word)
            trimmed = word.rstrip("\"')]")
            if trimmed.endswith(_SENTENCE_END) and not _is_abbreviation(trimmed):
                _flush()
                words = []
    _flush()
    return sentences


def _group_cues_into_paragraphs(cues):
    """Turn raw caption cues into readable paragraphs for the transcript panel.

    We rebuild the sentences (see _cues_to_sentences) and then group them a few
    at a time so the transcript reads like prose instead of a wall of one-liners.
    Returns a list of paragraphs, each a list of {"timestamp", "text"} sentences.
    """
    sentences = _cues_to_sentences(cues)
    return [
        sentences[i : i + _SENTENCES_PER_PARAGRAPH]
        for i in range(0, len(sentences), _SENTENCES_PER_PARAGRAPH)
    ]


class SegmentPage(QuizMixin, Page):
    video_url = models.URLField(blank=True)
    duration = models.DurationField(blank=True, null=True)

    width = models.PositiveIntegerField(blank=True, null=True)
    height = models.PositiveIntegerField(blank=True, null=True)
    aspect_ratio = models.FloatField(editable=False, default=0)

    # List of paragraphs, each a list of {"timestamp": "MM:SS", "text": "..."} cues,
    # parsed from the Vimeo transcript .vtt and pre-grouped so the page can render it
    # server-side (for SEO) with no per-request computation.
    transcript = models.JSONField(blank=True, default=list)

    content = StreamField(
        [
            ("rich_text", RichTextBlock()),
            ("markdown", MarkdownBlock()),
        ],
        use_json_field=True,
        blank=True,
        null=True,
    )

    content_panels = Page.content_panels + [
        FieldPanel("video_url"),
        FieldRowPanel(
            [
                FieldPanel("width"),
                FieldPanel("height"),
                FieldPanel("aspect_ratio", read_only=True),
                FieldPanel("duration", read_only=True),
            ]
        ),
        FieldPanel("transcript", read_only=True),
        MultiFieldPanel(
            [
                InlinePanel("materials", label="Materials"),
            ],
            heading="Segment Materials",
        ),
        FieldPanel("content"),
        InlinePanel("quizzes", label="Quizzes"),
    ]

    parent_page_types = ["ChapterPage"]
    subpage_types = []

    @property
    def formatted_duration(self):
        if not self.duration:
            return None
        total = int(self.duration.total_seconds())
        minutes, seconds = divmod(total, 60)
        return f"{minutes}:{seconds:02d}"

    @property
    def formatted_aspect_ratio(self):
        if not self.width or not self.height:
            return None
        from math import gcd
        g = gcd(self.width, self.height)
        return f"{self.width // g}:{self.height // g}"

    @property
    def course_title(self):
        chapter = self.get_parent()
        course = chapter.get_parent() if chapter else None
        return course.specific.title if course else ""

    def _get_adjacent_segment(self, direction):
        """
        Internal helper to get the next or previous segment.
        direction: "next" or "previous"
        """

        if direction not in ("next", "previous"):
            raise ValueError("direction must be 'next' or 'previous'")

        # Select the correct sibling lookup
        sibling_lookup = (
            self.get_next_siblings().live().specific()
            if direction == "next"
            else self.get_prev_siblings().live().specific()
        )

        # 1. Try sibling segments
        sibling = sibling_lookup.first()
        if sibling:
            return sibling

        # 2. No siblings -> look in next/previous chapter
        chapter = self.get_parent().specific

        chapter_lookup = (
            chapter.get_next_siblings().type(ChapterPage).live().specific()
            if direction == "next"
            else chapter.get_prev_siblings().type(ChapterPage).live().specific()
        )

        adjacent_chapter = chapter_lookup.first()
        if not adjacent_chapter:
            return None

        # 3. Select first/last segment of that chapter
        segment_lookup = (
            adjacent_chapter.get_children().type(SegmentPage).live().specific()
        )

        return segment_lookup.first() if direction == "next" else segment_lookup.last()

    def get_next_segment(self):
        return self._get_adjacent_segment("next")

    def get_previous_segment(self):
        return self._get_adjacent_segment("previous")

    def save(self, *args, **kwargs):
        # update slug to match title whenever it is changed
        self.slug = slugify(self.title)

        # auto calculate aspect ratio
        if self.width and self.height:
            self.aspect_ratio = (self.height / self.width) * 100
        else:
            self.aspect_ratio = 0

        # Detect if video_url changed before saving
        if self.pk:
            old_url = (
                SegmentPage.objects.filter(pk=self.pk)
                .values_list("video_url", flat=True)
                .first()
            )
            video_url_changed = old_url != self.video_url
        else:
            video_url_changed = bool(self.video_url)

        if video_url_changed and not self.video_url:
            self.duration = None
            self.width = None
            self.height = None
            self.aspect_ratio = 0

        result = super().save(*args, **kwargs)

        if video_url_changed and self.video_url:
            self._refresh_vimeo_duration()
        elif video_url_changed and not self.video_url:
            self._update_course_duration_seconds()

        return result

    def _refresh_vimeo_duration(self):
        from datetime import timedelta

        try:
            response = requests.get(
                "https://vimeo.com/api/oembed.json",
                params={"url": self.video_url, "maxwidth": 3840},
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()

            updates = {}

            seconds = data.get("duration")
            if seconds is not None:
                self.duration = timedelta(seconds=seconds)
                updates["duration"] = self.duration

            width = data.get("width")
            height = data.get("height")
            if width:
                self.width = width
                updates["width"] = width
            if height:
                self.height = height
                updates["height"] = height
            if width and height:
                self.aspect_ratio = (height / width) * 100
                updates["aspect_ratio"] = self.aspect_ratio

            if updates:
                SegmentPage.objects.filter(pk=self.pk).update(**updates)

            if "duration" in updates:
                self._update_course_duration_seconds()
        except Exception as e:
            logger.warning(
                "Failed to fetch Vimeo duration for segment %r (url=%s): %s",
                self.title,
                self.video_url,
                e,
            )

    def _update_course_duration_seconds(self):
        chapter = self.get_parent()
        if not chapter:
            return
        course = chapter.get_parent()
        if not course:
            return

        segments = SegmentPage.objects.filter(
            path__startswith=course.path,
        ).live()

        total_seconds = sum(
            int(seg.duration.total_seconds())
            for seg in segments
            if seg.duration
        )

        CoursePage.objects.filter(pk=course.pk).update(duration_seconds=total_seconds)

    def _refresh_vimeo_transcript(self):
        """
        Fetch and store this segment's transcript from Vimeo. Unlike
        _refresh_vimeo_duration, this is never called from save() -- transcripts
        aren't ready the instant a video is uploaded, so it's only triggered
        on demand via the Django admin actions in courses/admin.py.
        Returns True on success, False otherwise (never raises).
        """
        if not settings.VIMEO_ACCESS_TOKEN:
            logger.warning(
                "Cannot fetch Vimeo transcript for segment %r: VIMEO_ACCESS_TOKEN is not set",
                self.title,
            )
            return False

        match = re.search(r"vimeo\.com/(\d+)", self.video_url or "")
        if not match:
            logger.warning(
                "Cannot fetch Vimeo transcript for segment %r: no video ID found in url=%s",
                self.title,
                self.video_url,
            )
            return False
        video_id = match.group(1)

        try:
            response = requests.get(
                f"https://api.vimeo.com/videos/{video_id}/texttracks",
                headers={
                    "Authorization": f"Bearer {settings.VIMEO_ACCESS_TOKEN}",
                    "Accept": "application/vnd.vimeo.*+json;version=3.4",
                },
                timeout=15,
            )
            response.raise_for_status()
            tracks = response.json().get("data", [])

            if not tracks:
                logger.warning(
                    "No transcript track available yet for segment %r (video_id=%s)",
                    self.title,
                    video_id,
                )
                return False

            vtt_response = requests.get(tracks[0]["link"], timeout=15)
            vtt_response.raise_for_status()

            paragraphs = _group_cues_into_paragraphs(_vtt_to_cues(vtt_response.text))

            self.transcript = paragraphs
            SegmentPage.objects.filter(pk=self.pk).update(transcript=paragraphs)
            return True
        except Exception as e:
            logger.warning(
                "Failed to fetch Vimeo transcript for segment %r (url=%s): %s",
                self.title,
                self.video_url,
                e,
            )
            return False

    def serve(self, request):
        # Check parent course's coming soon restrictions
        chapter = self.get_parent()
        if chapter:
            course = chapter.get_parent()
            if course and hasattr(course, 'specific'):
                course = course.specific
                if hasattr(course, 'user_has_access') and not course.user_has_access(request.user):
                    return render(request, 'courses/coming_soon.html', {
                        'page': self,
                        'course': course,
                        'estimated_release': course.coming_soon,
                    }, status=403)

        # POST always wins
        if request.method == "POST":
            return self.handle_quiz_submission(request)

        context = self.get_context(request)

        hydrated = self.hydrate_quiz_from_progress(request)
        if hydrated:
            context.update(hydrated)

        return render(request, self.get_template(request), context)

    def get_context(self, request, *args, **kwargs):
        context = super().get_context(request, *args, **kwargs)

        # Vimeo
        if self.video_url:
            match = re.search(r"vimeo\.com/(\d+)", self.video_url)
            context["vimeo_id"] = match.group(1) if match else None
        context["transcript"] = self.transcript

        # Parent chapter
        # .specific is required: get_parent() returns a generic Page, which lacks
        # ChapterPage fields like is_intro. During normal routing Wagtail caches the
        # specific parent as an optimisation so the bug is invisible, but preview
        # bypasses routing and exposes it.
        chapter = self.get_parent()
        if chapter:
            chapter = chapter.specific
        context["chapter"] = chapter

        # Parent course
        course = None
        if chapter:
            parent_course = chapter.get_parent()
            if parent_course and hasattr(parent_course, "specific"):
                course = parent_course.specific
        context["course"] = course

        # ---------------------------------------
        # MATERIALS
        # For current segment, chapter & course
        # ---------------------------------------
        context["segment_materials"] = self.materials.all()

        # Template still expects these keys so they must exist
        from .models import ChapterMaterial, CourseMaterial

        context["chapter_materials"] = (
            chapter.materials.all()
            if chapter and hasattr(chapter, "materials")
            else ChapterMaterial.objects.none()
        )
        context["course_materials"] = (
            course.materials.all()
            if course and hasattr(course, "materials")
            else CourseMaterial.objects.none()
        )

        # Alias for template
        context["segment"] = self

        user = request.user
        # Defaults for anonymous users
        context["segment_progress"] = None
        context["chapter_progress"] = None
        context["course_progress"] = None
        context["segments_in_chapter"] = []
        context["segments_progress_list"] = []
        context["chapters_in_course"] = []
        context["chapters_progress_list"] = []
        context["chapter_percent_complete"] = 0
        context["course_percent_complete"] = 0

        # Get chapters and segments (to be used for both anonymous and signed in users)
        # Use select_related for content_type to reduce queries from .specific()
        chapters = (
            course.get_children()
            .type(ChapterPage)
            .live()
            .select_related('content_type')
            .specific()
        )

        # Prefetch all segments once with their quizzes
        all_segments = (
            SegmentPage.objects.filter(path__startswith=course.path)
            .live()
            .select_related('content_type')
            .specific()
            .prefetch_related('quizzes')
        )

        # Build quiz lookup map early so we can use it for current segment too
        from courses.models import Quiz
        quiz_map = {}
        all_quiz_list = list(Quiz.objects.filter(segment__in=all_segments).select_related('segment'))
        for quiz in all_quiz_list:
            if quiz.segment_id not in quiz_map:
                quiz_map[quiz.segment_id] = quiz

        # Get quiz for current segment from the map (no extra query)
        context["quiz"] = quiz_map.get(self.id)

        # Calculate segment and chapter numbers using cached data to avoid COUNT queries
        # Segment number within chapter
        segments_in_chapter = [s for s in all_segments if s.path.startswith(chapter.path) and s.path != chapter.path]
        segments_in_chapter_sorted = sorted(segments_in_chapter, key=lambda s: s.path)
        start = 0 if (course and course.zero_indexed_video_segments) else 1
        segment_number = start
        for idx, seg in enumerate(segments_in_chapter_sorted, start):
            if seg.id == self.id:
                segment_number = idx
                break
        context["segment_number"] = segment_number

        # Chapter number within course (skip intro chapters)
        if chapter:
            if chapter.is_intro:
                context["chapter_number"] = None
            else:
                chapters_sorted = sorted(chapters, key=lambda c: c.path)
                chapter_number = 0
                for ch in chapters_sorted:
                    if not ch.is_intro:
                        chapter_number += 1
                    if ch.id == chapter.id:
                        break
                context["chapter_number"] = chapter_number
        else:
            context["chapter_number"] = None

        # Build a mapping of chapter_id -> segments to avoid get_parent() calls
        segments_by_chapter = {}

        for segment in all_segments:
            # Use path-based parent detection to avoid query
            # Segment path is like '000100020001000200010001', chapter is parent
            chapter_path = segment.path[:-4]  # Remove last 4 chars to get parent path
            # Find chapter by matching path
            for chapter in chapters:
                if chapter.path == chapter_path:
                    if chapter.id not in segments_by_chapter:
                        segments_by_chapter[chapter.id] = []
                    segments_by_chapter[chapter.id].append(segment)
                    break

        if user.is_authenticated:

            # -----------------------------
            # 1. Current segment progress
            # -----------------------------
            seg_prog = (
                SegmentProgress.objects.filter(user=user, segment=self)
                .values_list("percent_watched", flat=True)
                .first()
            )

            context["segment_progress"] = 0 if seg_prog is None else seg_prog

            chapter = context.get("chapter")
            course = context.get("course")

            # -----------------------------
            # Chapters + segments + progress
            # -----------------------------

            context["chapters_in_course"] = chapters
            context["chapter_data"] = []

            # Segment progress lookup
            segment_progress_map = {
                p.segment_id: p
                for p in SegmentProgress.objects.filter(
                    user=user,
                    segment__in=all_segments,
                )
            }

            # Chapter progress lookup
            chapter_progress_map = {
                p.chapter_id: p
                for p in ChapterProgress.objects.filter(
                    user=user,
                    chapter__in=chapters,
                )
            }

            display_chapter_number = 0
            non_intro_segments_total = 0
            non_intro_segments_done = 0

            for chapter in chapters:
                segments = segments_by_chapter.get(chapter.id, [])

                completed_segments = 0
                segment_rows = []

                for segment in segments:
                    prog = segment_progress_map.get(segment.id)
                    is_complete = prog and prog.percent_watched >= 100

                    if is_complete:
                        completed_segments += 1

                    # Get quiz from prebuilt map - no database query
                    quiz = quiz_map.get(segment.id)

                    segment_rows.append(
                        {
                            "segment": segment,
                            "progress": prog,
                            "completed": is_complete,
                            "quiz": quiz,
                        }
                    )

                chapter_complete = (
                    completed_segments == len(segments) and len(segments) > 0
                )

                if not chapter.is_intro:
                    display_chapter_number += 1
                    non_intro_segments_total += len(segments)
                    non_intro_segments_done += completed_segments

                context["chapter_data"].append(
                    {
                        "chapter": chapter,
                        "is_intro": chapter.is_intro,
                        "chapter_number": None if chapter.is_intro else display_chapter_number,
                        "segments": segment_rows,
                        "completed": chapter_complete,
                        "percent_complete": (
                            int((completed_segments / len(segments)) * 100)
                            if segments
                            else 0
                        ),
                    }
                )

            # Course percent based on individual segment completion (exclude intro chapters)
            if non_intro_segments_total:
                context["course_percent_complete"] = int(
                    (non_intro_segments_done / non_intro_segments_total) * 100
                )
        else:

            # For anonymous users, provide simpler list of chapters and segments

            context["chapter_data"] = []
            display_chapter_number = 0

            for chapter in chapters:
                segments = segments_by_chapter.get(chapter.id, [])
                segment_rows = []
                for segment in segments:
                    # Get quiz from prebuilt map - no database query
                    quiz = quiz_map.get(segment.id)

                    segment_rows.append(
                        {
                            "segment": segment,
                            "quiz": quiz,
                        }
                    )

                if not chapter.is_intro:
                    display_chapter_number += 1

                context["chapter_data"].append(
                    {
                        "chapter": chapter,
                        "is_intro": chapter.is_intro,
                        "chapter_number": None if chapter.is_intro else display_chapter_number,
                        "segments": segment_rows,
                    }
                )

        return context


class Quiz(ClusterableModel):
    title = models.CharField(max_length=255, blank=True)
    segment = ParentalKey(
        SegmentPage,
        related_name="quizzes",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )

    panels = [
        FieldPanel("title"),
        InlinePanel("questions", label="Questions"),
    ]

    def __str__(self):
        return f"Quiz for {self.segment}"


class Question(Orderable, ClusterableModel):
    quiz = ParentalKey(Quiz, related_name="questions", on_delete=models.CASCADE)
    text = models.TextField()
    code_snippet = models.TextField(blank=True)

    panels = [
        FieldPanel("text"),
        FieldPanel("code_snippet"),
        InlinePanel("choices", label="Choices"),
    ]

    class Meta:
        ordering = ["sort_order"]

    def __str__(self):
        return self.text


class Choice(Orderable):
    question = ParentalKey("Question", related_name="choices", on_delete=models.CASCADE)
    text = models.TextField()
    is_correct = models.BooleanField(default=False)

    panels = [
        FieldPanel("text"),
        FieldPanel("is_correct"),
    ]

    class Meta:
        ordering = ["sort_order"]

    def __str__(self):
        return self.text


class ChapterProgress(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    chapter = models.ForeignKey(ChapterPage, on_delete=models.CASCADE)
    completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("user", "chapter")

    def __str__(self):
        return f"{self.user} completed {self.chapter}: {self.completed}"


class CourseProgress(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    course = models.ForeignKey(CoursePage, on_delete=models.CASCADE)
    completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("user", "course")

    def __str__(self):
        return f"{self.user} completed {self.course}: {self.completed}"


class SegmentProgress(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    segment = models.ForeignKey(SegmentPage, on_delete=models.CASCADE)
    percent_watched = models.FloatField(default=0)
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "segment")

    def __str__(self):
        return f"{self.user} watched {self.segment}: {self.percent_watched}%"


class QuizProgress(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    quiz = models.ForeignKey(Quiz, on_delete=models.CASCADE)
    completed = models.BooleanField(default=False)
    score = models.IntegerField(default=0, null=True, blank=True)
    last_updated = models.DateTimeField(auto_now=True)
    answers_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        unique_together = ("user", "quiz")
