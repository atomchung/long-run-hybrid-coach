"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.14"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "e6a41f7a2ebe97cb8b6e9b94a67b73806268d35f6c9a499e4d5d2a2bc8925657"
INSTRUCTIONS_SHA256 = "fbf17443167b3ceaab7d6a60fe78c1ed90ac4c6fc51f88bb5d8ef92b5fa48fae"
