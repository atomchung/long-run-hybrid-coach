"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.14"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "cb72b9e4c8dc151f63103c856bcf7fca060f1102bfad708d4f96ab0ecaeb35a9"
INSTRUCTIONS_SHA256 = "fbf17443167b3ceaab7d6a60fe78c1ed90ac4c6fc51f88bb5d8ef92b5fa48fae"
