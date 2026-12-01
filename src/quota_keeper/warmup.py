"""Shared translation task for starting idle quota timers."""

STANDARD_TIER = "standard"
STANDARD_INPUT_TOKENS = 100
STANDARD_OUTPUT_TOKENS = 100

STANDARD_PROMPT = (
    "Translate these notices into Simplified Chinese. Return only the three numbered translations, without tools.\n"
    "1. The east station entrance is closed today while staff repair its sliding doors. Please use the west entrance.\n"
    "2. The last bus leaves the library at nine. Have your ticket ready and let passengers off before boarding.\n"
    "3. The information desk can help you find the right platform and check the departure time for your return trip."
)
