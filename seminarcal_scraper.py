import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag
from ics import Calendar, Event

URL = "https://www.economics.utoronto.ca/research/seminars?dateRange=2026"
TORONTO_TZ = ZoneInfo("America/Toronto")
SERIES_TAG = "ECO_SEMINAR"
UID_NAMESPACE = uuid.UUID("b59e11d6-02b2-4d26-9e9b-4c233a33e313")


# ---------- Helpers ----------

def fetch_page(url: str) -> BeautifulSoup:
    """Fetch *url* and return a parsed BeautifulSoup object.

    Raises:
        requests.HTTPError: If the server returns a non-2xx status code.
    """
    resp = requests.get(url)
    resp.raise_for_status()
    return BeautifulSoup(resp.text, "html.parser")


def safe_text(tag: Tag | None) -> str:
    """Return the stripped text content of *tag*, or an empty string if *tag* is None."""
    return tag.get_text(strip=True) if tag else ""


def parse_datetime_location(
    date_str: str,
) -> tuple[datetime, datetime, str] | tuple[None, None, None]:
    """Parse a seminar date/time/location string into structured components.

    Expected format::

        "Wednesday, October 15 2025 12:30–14:00, Rotman, room 147"

    Location strings are normalized:
        - ``"Max Gluskin House, room NNN"``  →  ``"GE NNN"``
        - ``"Rotman, room NNN"``             →  ``"RT NNN"``

    Args:
        date_str: Raw date/time/location string scraped from the seminar page.

    Returns:
        A ``(start_datetime, end_datetime, location)`` tuple on success, or
        ``(None, None, None)`` if *date_str* does not match the expected pattern.
    """
    pattern = (
        r"[A-Za-z]+,\s+([A-Za-z]+\s+\d{1,2}\s+\d{4})\s+"
        r"(\d{1,2}:\d{2})–(\d{1,2}:\d{2}),\s*(.*)"
    )
    m = re.match(pattern, date_str)
    if not m:
        return None, None, None

    date_part, start_time_str, end_time_str, location = m.groups()

    if location.startswith("Max Gluskin House, room"):
        location = location.replace("Max Gluskin House, room", "GE")
    elif location.startswith("Rotman, room"):
        location = location.replace("Rotman, room", "RT")

    date_obj = datetime.strptime(date_part, "%B %d %Y")
    start_dt = datetime.strptime(start_time_str, "%H:%M")
    end_dt = datetime.strptime(end_time_str, "%H:%M")

    start_datetime = datetime.combine(date_obj.date(), start_dt.time())
    end_datetime = datetime.combine(date_obj.date(), end_dt.time())

    # Seminars are almost never scheduled between midnight and 9am; a start
    # time in that window is typically a 12-hour (AM/PM) data-entry error on
    # the source site, so shift both times forward by 12 hours to correct it.
    if start_datetime.hour < 9:
        start_datetime += timedelta(hours=12)
        end_datetime += timedelta(hours=12)

    # Older entries sometimes have an end time that is not after the start
    # (e.g. "12:10-01:30", or start == end). Try the same 12-hour fix on the
    # end time, and otherwise fall back to a one-hour seminar.
    if end_datetime <= start_datetime:
        end_datetime += timedelta(hours=12)
        if end_datetime <= start_datetime or end_datetime - start_datetime > timedelta(hours=6):
            end_datetime = start_datetime + timedelta(hours=1)

    return start_datetime, end_datetime, location


def normalize_paper_link(href: str) -> str:
    """Map the site's new paper URL back to the form it had before the redesign.

    The site now links papers as ``research/seminars/N/paper``; it previously
    used ``index.php/research/seminars/N/paper``. Both resolve to the same
    file. The link is part of each event's UID, so keep the old form to avoid
    changing UIDs (which would duplicate events in subscribed calendars).
    """
    m = re.fullmatch(r"(https?://www\.economics\.utoronto\.ca)/research/seminars/(\d+)/paper", href)
    if m:
        return f"{m.group(1)}/index.php/research/seminars/{m.group(2)}/paper"
    return href


def visible_text(tag: Tag) -> str:
    """Return *tag*'s text with ``aria-hidden`` decorations removed and whitespace collapsed."""
    tag = BeautifulSoup(str(tag), "html.parser")
    for hidden in tag.find_all(attrs={"aria-hidden": "true"}):
        hidden.decompose()
    return re.sub(r"\s+", " ", tag.get_text()).strip()


def extract_series_and_organizers(
    card: Tag,
) -> tuple[str, str, list[str]]:
    """Extract the seminar series name and organizer list from a card element.

    The first ``a.pd-tag`` is the series. Any further series tags (co-hosting
    series) are listed before the people in the ``Organizer(s):`` meta line,
    matching how the old site presented them.

    Args:
        card: A ``li.pd-card`` BeautifulSoup tag.

    Returns:
        A ``(series, organizers_string, organizer_list)`` tuple where
        *organizers_string* is a comma-joined version of *organizer_list*.
    """
    tags = [a.get_text(strip=True) for a in card.select("div.pd-tags a.pd-tag")]
    series = tags[0] if tags else ""
    organizer_list: list[str] = tags[1:]

    for meta in card.find_all("div", class_="pd-meta"):
        if meta.get_text(" ", strip=True).startswith("Organizer"):
            organizer_list += [a.get_text(strip=True) for a in meta.find_all("a")]

    if series and series in organizer_list:
        organizer_list = [o for o in organizer_list if o != series]

    return series, ", ".join(organizer_list), organizer_list


# ---------- Parsing ----------

# Type alias for the seminar data dict
SeminarDict = dict[str, str | datetime | bool | list[str] | None]

def parse_seminar_card(card: Tag) -> SeminarDict | None:
    """Parse a single ``li.pd-card`` element into a seminar data dict.

    Cancellation is detected via the ``is-cancelled`` class on the card (or a
    "Cancelled" tag). The title is prefixed with ``"CANCELLED: "`` when
    applicable.

    Args:
        card: A ``li.pd-card`` BeautifulSoup tag.

    Returns:
        A dict with keys ``title``, ``speaker``, ``start``, ``end``,
        ``location``, ``series``, ``organizers``, ``speaker_link``,
        ``title_link``, ``cancelled``, and ``_organizer_list``, or ``None``
        if the card is missing required fields.
    """
    is_cancelled = "is-cancelled" in (card.get("class") or []) or any(
        "cancel" in t.get_text(strip=True).lower() for t in card.select("span.pd-tag")
    )

    speaker = ""
    speaker_link = ""
    speaker_tag = card.find("h3")
    if isinstance(speaker_tag, Tag):
        speaker = speaker_tag.get_text(" ", strip=True)
        speaker_link_tag = speaker_tag.find("a")
        speaker_link = speaker_link_tag.get("href", "") if isinstance(speaker_link_tag, Tag) else ""

    institution_tag = card.find("div", class_="pd-title")
    institution = safe_text(institution_tag if isinstance(institution_tag, Tag) else None)
    if institution:
        speaker = f"{speaker} ({institution})"

    title = ""
    title_link = ""
    paper_tag = card.find("p", class_="pd-paper")
    if isinstance(paper_tag, Tag):
        co_tag = paper_tag.find("span", class_="pd-co")
        coauthors = ""
        if isinstance(co_tag, Tag):
            co_tag.extract()
            for hidden in co_tag.find_all(class_="pd-hidden"):
                hidden.decompose()
            coauthors = co_tag.get_text().strip()
        title = paper_tag.get_text().strip()
        if coauthors:
            # Old site format: "Title(joint with A and B)"
            title += f"({coauthors[:1].lower()}{coauthors[1:]})"
        title_link_tag = paper_tag.find("a")
        if isinstance(title_link_tag, Tag):
            title_link = normalize_paper_link(title_link_tag.get("href", ""))

    if is_cancelled:
        title = f"CANCELLED: {title}"

    # Rebuild the old "Weekday, Month D YYYY HH:MM–HH:MM, Location" string.
    date_tag = card.select_one("time.pd-date span.pd-hidden")
    meta_tag = card.find("div", class_="pd-meta")
    date_str = safe_text(date_tag if isinstance(date_tag, Tag) else None)
    if not date_str or not isinstance(meta_tag, Tag):
        print("Skipping item with no date:", title)
        return None
    date_str = f"{date_str} {visible_text(meta_tag)}"

    start_dt, end_dt, location = parse_datetime_location(date_str)
    if not start_dt:
        print("Could not parse date format:", date_str)
        return None

    series, organizers, organizer_list = extract_series_and_organizers(card)

    seminar: SeminarDict = {
        "title": title,
        "speaker": speaker,
        "start": start_dt,
        "end": end_dt,
        "location": location,
        "series": series,
        "organizers": organizers,
        "speaker_link": speaker_link,
        "title_link": title_link,
        "cancelled": is_cancelled,
        "_organizer_list": organizer_list,
    }

    print(f"\n Seminar: {title} | {speaker} | {series} | {organizers}")
    print(f"          {start_dt} - {end_dt} | {location} | Cancelled: {is_cancelled}")

    return seminar


# ---------- Calendar building ----------

def add_seminar_event(cal: Calendar, seminar: SeminarDict) -> None:
    """Build an :class:`ics.Event` from *seminar* and add it to *cal*.

    Cancelled seminars are skipped. Event UIDs are deterministic (UUID v5)
    so that re-importing the calendar does not create duplicate events in
    clients that support ``UID``-based deduplication.

    The event description is formatted as HTML with bolded field labels and,
    where available, hyperlinks for the paper title and speaker profile.

    Args:
        cal: The :class:`ics.Calendar` to add the event to.
        seminar: A seminar dict as returned by :func:`parse_seminar_card`.
    """
    if seminar.get("cancelled", False):
        return

    start_value = seminar.get("start")
    end_value = seminar.get("end")
    if not isinstance(start_value, datetime) or not isinstance(end_value, datetime):
        return

    start_local = start_value.replace(tzinfo=TORONTO_TZ)
    end_local = end_value.replace(tzinfo=TORONTO_TZ)

    speaker_value = seminar.get("speaker", "")
    speaker_raw: str = speaker_value if isinstance(speaker_value, str) else ""
    inst_match = re.search(r"\(([^()]*(?:\([^()]*\)[^()]*)*)\)$", speaker_raw)
    institution = inst_match.group(1) if inst_match else ""
    speaker_clean = re.sub(r"\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)$", "", speaker_raw).strip()

    uid_string = (
        f"{start_value.isoformat()}|"
        f"{seminar.get('title_link') or seminar.get('title')}|"
        f"{seminar.get('speaker_link')}"
    )
    stable_uid = uuid.uuid5(UID_NAMESPACE, uid_string)

    title_part = (
        f"<b>Title:</b> <a href=\"{seminar['title_link']}\">{seminar['title']}</a>\n"
        if seminar.get("title_link")
        else f"<b>Title:</b> {seminar.get('title', '')}\n"
    )
    speaker_link_part = (
        f"<b>Speaker link:</b> {seminar['speaker_link']}\n"
        if seminar.get("speaker_link")
        else ""
    )

    event = Event()
    event.name = speaker_clean
    event.begin = start_local
    event.end = end_local
    location_value = seminar.get("location")
    event.location = location_value if isinstance(location_value, str) else None
    series_value = seminar.get("series")
    series_category = series_value if isinstance(series_value, str) else ""
    event.categories = sorted({SERIES_TAG, series_category})
    event.uid = f"{SERIES_TAG}-{stable_uid}"
    event.description = (
        title_part
        + f"<b>Institution:</b> {institution}\n"
        + f"<b>Series:</b> {seminar.get('series', '')}\n"
        + f"<b>Organizers:</b> {seminar.get('organizers', '')}\n"
        + speaker_link_part
    )

    cal.events.add(event)


def build_calendar(seminars: list[SeminarDict]) -> Calendar:
    """Build and return an :class:`ics.Calendar` from a list of seminar dicts.

    Args:
        seminars: List of dicts as returned by :func:`parse_seminar_card`.

    Returns:
        A populated :class:`ics.Calendar` instance.
    """
    cal = Calendar()
    for seminar in seminars:
        add_seminar_event(cal, seminar)
    return cal


def serialize_sorted(cal: Calendar) -> str:
    """Serialize *cal* with events in a stable (start time, UID) order.

    ``Calendar.events`` is an unordered set, so the default serialization
    reshuffles events whenever the set changes, producing noisy git diffs.
    """
    text = cal.serialize()
    head, sep, rest = text.partition("BEGIN:VEVENT")
    if not sep:
        return text
    body, end_sep, tail = (sep + rest).rpartition("END:VCALENDAR")
    blocks = re.findall(r"BEGIN:VEVENT.*?END:VEVENT\r?\n?", body, flags=re.S)

    def key(block: str) -> tuple[str, str]:
        start = re.search(r"^DTSTART[^:]*:(\S+)", block, flags=re.M)
        uid = re.search(r"^UID:(\S+)", block, flags=re.M)
        return (start.group(1) if start else "", uid.group(1) if uid else "")

    nl = "\r\n" if "\r\n" in text else "\n"
    blocks = [b if b.endswith("\n") else b + nl for b in blocks]
    return head + "".join(sorted(blocks, key=key)) + end_sep + tail


# ---------- Main ----------

def main() -> None:
    """Scrape the UofT Economics seminar page and write ``seminars.ics``.

    Fetches :data:`URL`, parses every ``li.pd-card`` card, builds an iCal
    calendar, and writes it to ``seminars.ics`` in the current directory.
    """
    soup = fetch_page(URL)

    bodies = soup.select("li.pd-card")
    if not bodies:
        # Fail loudly rather than overwrite seminars.ics with an empty calendar
        # if the site layout changes again.
        raise SystemExit("No seminar cards (li.pd-card) found; has the page layout changed?")

    seminars: list[SeminarDict] = []
    for item in bodies:
        parsed = parse_seminar_card(item)
        if parsed:
            seminars.append(parsed)

    print(f"\nTotal seminars parsed: {len(seminars)}")

    cal = build_calendar(seminars)

    with open("seminars.ics", "w", encoding="utf-8") as f:
        f.write(serialize_sorted(cal))

    print("💾 Calendar saved to seminars.ics")


if __name__ == "__main__":
    main()