"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.21"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "b5f034ad8747d0cad8730dff3745ec94f35db79bb7b79da29e56ae35ab8355c9"
INSTRUCTIONS_SHA256 = "d5e126a1e05ce0bd7b35d95e57c294dbc5d71937ed27701861cb6ce495698911"
TRAINING_JUDGMENT_SHA256 = "9b9cf4bb2289db38d2c422221df036c131b2085da837afd2c4e014c23361a8c1"
