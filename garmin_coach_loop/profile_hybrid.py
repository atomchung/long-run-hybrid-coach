"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.21"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 23
TOOL_CATALOGUE_SHA256 = "83fcec5faf00b401801068718eb095be706008a518521bf6c2830f7988e1ac8a"
INSTRUCTIONS_SHA256 = "e8ca3fcbbea9d84e57f590eeda92292f2e0810edce2903de99dc6d0b1fb1e50f"
TRAINING_JUDGMENT_SHA256 = "9b9cf4bb2289db38d2c422221df036c131b2085da837afd2c4e014c23361a8c1"
