"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.24"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 23
TOOL_CATALOGUE_SHA256 = "b93ade71fdab18b463b11421af577475c82f3986b484aa569ec2ce4d42c47572"
INSTRUCTIONS_SHA256 = "e8ca3fcbbea9d84e57f590eeda92292f2e0810edce2903de99dc6d0b1fb1e50f"
TRAINING_JUDGMENT_SHA256 = "9b9cf4bb2289db38d2c422221df036c131b2085da837afd2c4e014c23361a8c1"
