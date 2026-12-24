"""The session's start time, worked out from when a camera started filming.

The app needs the time in every title to tell a 6pm and a 7pm session apart.
Cameras start a little after kick-off, or up to 8 minutes before it, so:
6:11pm -> 6pm, 7:12pm -> 7pm, 9:28am -> 9:30am, 6:53pm -> 7pm.
"""

EARLY_MINUTES = 8


def session_time_label(start):
    """'6pm' / '9:30am' for a London datetime: the half hour it belongs to."""
    minutes = ((start.hour * 60 + start.minute + EARLY_MINUTES) // 30 * 30) % (24 * 60)
    hour, minute = divmod(minutes, 60)
    clock = f"{hour % 12 or 12}" + (f":{minute:02d}" if minute else "")
    return f"{clock}{'am' if hour < 12 else 'pm'}"
