"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.19"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "5b9d3dafd571cc18cbd08db6caacfa0a156122906e5233d529601346e7596a58"
INSTRUCTIONS_SHA256 = "b3114afd3c7128afdd3d634e9ca6d22c4306ba1f5f53c74a59005e197fd5cc23"
TRAINING_JUDGMENT_SHA256 = "b3bd4b5ed67a57b677d82c7f9332642c377682db33d4a1b7eb90898c03fba4e7"
