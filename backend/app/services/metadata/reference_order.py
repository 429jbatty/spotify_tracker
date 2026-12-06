"""Date-first ordering of official release summaries."""

import calendar

# Medium order from ListenBrainz mbid_mapping/mapping/custom_sorts.py, commit 15fb4f9.
_FORMATS = (
    'cd', 'sacd', 'minidisc', 'dat', 'digital media', 'dcc', 'hdcd', 'usb flash drive',
    'slotmusic', 'umd', 'cd-r', '8cm cd', 'blu-spec cd', 'shm-cd', 'hqcd', 'hybrid sacd',
    'cd+g', '8cm cd+g', 'enhanced cd', 'data cd', 'dts cd', 'playbutton', 'music card',
    '3.5" floppy disk', 'shm-sacd', 'ced', 'copy control cd', 'sd card',
    'hybrid sacd (cd layer)', 'hybrid sacd (sacd layer)', 'playtape', 'hipac', 'floppy disk',
    'zip disk', 'vinyldisc (cd side)', 'vinyldisc', 'dvd', 'dualdisc', 'laserdisc',
    '8" laserdisc', '12" laserdisc', 'hd-dvd', 'dvd-audio', 'dvd-video', 'blu-ray', 'vcd',
    'svcd', 'cdv', 'dvdplus', 'vhd', 'dualdisc (dvd-video side)', 'dualdisc (dvd-audio side)',
    'dualdisc (cd side)', 'dvdplus (dvd-audio side)', 'dvdplus (dvd-video side)',
    'dvdplus (cd side)', 'vinyldisc (dvd side)', 'blu-ray-r', 'vinyl', '7" vinyl', '10" vinyl',
    '12" vinyl', 'reel-to-reel', 'cassette', 'cartridge', '8-track cartridge', 'other',
    'wax cylinder', 'piano roll', 'vinyldisc (vinyl side)', 'vhs', 'betamax',
    'edison diamond disc', 'flexi-disc', '7" flexi-disc', 'shellac', '10" shellac',
    '12" shellac', '7" shellac', 'pathe disc', 'phonograph record',
)
_FORMAT_RANK = {name: rank for rank, name in enumerate(_FORMATS)}


def representative_order(release):
    """Sort by latest possible date, precision, format, country and stable ID.

    Args:
        release: Official release summary with an optional partial date and media.
    """
    parts = (release.get("date") or "").split("-")
    try:
        year = int(parts[0])
        month = int(parts[1]) if len(parts) > 1 else 12
        day = int(parts[2]) if len(parts) > 2 else calendar.monthrange(year, month)[1]
        if not 1 <= year <= 9999 or len(parts) > 3 or day < 1 or day > calendar.monthrange(year, month)[1]:
            raise ValueError
        date_key = (year, month, day, -len(parts))
    except (ValueError, IndexError):
        date_key = (9999, 12, 31, 0)
    formats = [_FORMAT_RANK.get(str(m.get("format") or "").casefold(), len(_FORMATS))
               for m in release.get("medium-list", [])]
    return (*date_key, min(formats, default=len(_FORMATS)), release.get("country") or "", release.get("id") or "")


def unsuitable_video_program(release):
    """Identify video tracks or a mixed audio/video package in an edition.

    Args:
        release: MusicBrainz release summary or full release with media and recordings.
    """
    media = release.get("medium-list", [])
    formats = {str(medium.get("format") or "").casefold() for medium in media}
    if formats.intersection({"dvd-video", "vhs", "vcd", "svcd", "betamax", "dualdisc (dvd-video side)",
                             "dvdplus (dvd-video side)"}):
        return True
    # A generic DVD/Blu-ray bundled with another format is ambiguous. Explicit
    # DVD-Audio remains eligible, subject to the duplicate-program check.
    if len(formats) > 1 and formats.intersection({"dvd", "blu-ray", "blu-ray-r"}):
        return True
    return any(str((track.get("recording") or {}).get("video")).casefold() == "true"
               for medium in media for track in medium.get("track-list", []))
