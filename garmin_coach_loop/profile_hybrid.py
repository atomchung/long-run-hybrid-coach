"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.15"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "ba21467c02eb956a94cbdbecc7a25165b4fb89eabbcb03220621dc34b3b007f8"
INSTRUCTIONS_SHA256 = "fbf17443167b3ceaab7d6a60fe78c1ed90ac4c6fc51f88bb5d8ef92b5fa48fae"
