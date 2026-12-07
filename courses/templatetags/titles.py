from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def page_title(context, course_first=False):
    """
    Title of the current page, without the site name.

    Inside a course, adds the course name:
    - default (tab title): "1.2 Segment - Course", so the segment shows first in tabs
    - course_first (og:title): "Course - Segment", for link previews

    Used in base.html as the default for the `head_title` block (allauth's block
    name), which templates override to set their own title. The <title> lives in
    base.html, not an include, because blocks inside includes can't be overridden.
    The site name is added there, on every page except the home.
    """
    page = context.get("page")
    if not page:
        return ""

    title = page.seo_title or page.title
    course = context.get("course")

    # Outside a course, or on the course page itself
    if not course or page.pk == course.pk:
        return title

    if course_first:
        return f"{course.title} - {title}"

    chapter_number = context.get("chapter_number")
    segment_number = context.get("segment_number")
    if chapter_number and segment_number is not None:
        title = f"{chapter_number}.{segment_number} {title}"

    return f"{title} - {course.title}"

