"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.15"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "28f68af28e9baaae9a00d166988d5da5073a92c7111abd8fdec8adc3c4df7893"
INSTRUCTIONS_SHA256 = "fbf17443167b3ceaab7d6a60fe78c1ed90ac4c6fc51f88bb5d8ef92b5fa48fae"
