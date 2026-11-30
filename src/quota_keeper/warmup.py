"""Shared translation tasks for starting idle quota timers."""

OUTPUT_TOKENS = {"low": 1_000, "medium": 5_000, "high": 20_000}

# This fixed corpus controls the amount of text without asking the model to
# invent material or count its own tokens. The route number varies by batch.
_NOTICES = (
    "Route {batch} will leave from the east entrance today because workers are repairing the passenger shelter beside the main station entrance.",
    "Please have your ticket ready before boarding and let passengers leave the vehicle before stepping forward to ask the driver a question.",
    "The next Route {batch} service will arrive in twelve minutes, and the information screen will show any changes to the expected departure time.",
    "A staff member at the information desk can help you plan a transfer, find a lift, or check the timetable for your return journey.",
    "Passengers travelling with a bicycle should use the marked boarding area near the rear door and keep the aisle clear for other passengers.",
    "From Monday morning, Route {batch} will stop across the street from the library while the pavement outside the usual stop is being replaced.",
    "If you leave something on the bus, note the service number, the direction of travel, and the approximate time you got off the vehicle.",
    "The final Route {batch} departure on Sundays is ten minutes earlier than usual, so please check the updated timetable before leaving home.",
    "The driver will announce the next stop shortly before arrival, and a display above the front door will show the same information in writing.",
    "Passengers needing extra time to board can wait beside the blue sign, where the driver can see them clearly when the vehicle arrives.",
    "Route {batch} will follow a temporary route past the market until the evening road closure ends, then return to its regular stops.",
    "Please keep luggage out of the doorway and place small bags beneath your seat so that passengers can move through the vehicle safely.",
    "The ticket office will open half an hour before the first Route {batch} service and close shortly after the last vehicle leaves the station.",
    "If the ticket machine is unavailable, speak to a member of staff at the station entrance before boarding and keep any receipt they give you.",
    "During the festival, marked signs will guide Route {batch} passengers to a temporary stop beside the public garden on the other side of the square.",
    "The shelter at this stop offers limited protection from the rain, but a covered waiting room is available inside the station next to the stairs.",
    "Passengers transferring from Route {batch} should allow at least eight minutes to reach the opposite platform using the footbridge or the lift.",
    "Please tell the driver if the stop announcement is unclear, especially when road traffic delays a service and the usual stopping order changes.",
    "After nine in the evening, passengers can use the well-lit exit on River Street, which is closer to the taxi stand and bicycle racks.",
    "The Route {batch} timetable posted at this stop applies on weekdays, while the smaller notice below it lists weekend and public holiday departures.",
    "If your journey includes a transfer, keep your ticket until you have reached your final stop in case staff ask to see it on the second vehicle.",
    "The driver will wait until everyone has moved away from the doors before leaving, so please stand behind the marked line while the vehicle stops.",
    "A new map near the Route {batch} stop shows the walking routes to the hospital, the sports centre, and the nearest accessible station entrance.",
    "Questions about this week's timetable can be answered at the information desk, which remains open until the final scheduled departure each evening.",
)


def build_translation_prompt(tier: str) -> str:
    """Return the same prompt for every provider at the requested tier."""
    batches = OUTPUT_TOKENS[tier] // OUTPUT_TOKENS["low"]
    count = len(_NOTICES)
    notices = "\n".join(f"{i:02d}. {notice}" for i, notice in enumerate(_NOTICES, start=1))
    return (
        "Translate the following English public transport notices into natural Simplified Chinese.\n"
        f"Produce {batches} batch(es), numbered 1 through {batches}. In each batch translate all "
        f"{count} notices in order. Replace each literal {{batch}} in the source with the current batch number.\n"
        f"Output exactly {batches * count} lines. Prefix each line with B<batch>-L<two-digit notice number> | "
        "followed by the Chinese translation. Preserve the meaning, numbers, and times. Write every line "
        "in full, including repeated notices. Use only the given source. Output only the numbered "
        "translations, with no headings, summaries, or code blocks. Complete the task in one reply "
        "without tools, external lookups, or files.\n\n"
        f"English source:\n{notices}"
    )
