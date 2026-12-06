"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.20"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "70ebe205bc39232cf09fbb142e1bf3f1d756a8112465b57cb171ae431512d2f0"
INSTRUCTIONS_SHA256 = "ece42ac580d35f9be9ce40f6faed5b3463ec685f3b64e632840ef73e25df09f8"
TRAINING_JUDGMENT_SHA256 = "9b9cf4bb2289db38d2c422221df036c131b2085da837afd2c4e014c23361a8c1"
