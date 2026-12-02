"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.16"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "9d4bd24ad58ccd003d3ed3cc8bd679bb542eb1a4cfe6185d4bdd5af35ead83b1"
INSTRUCTIONS_SHA256 = "b3114afd3c7128afdd3d634e9ca6d22c4306ba1f5f53c74a59005e197fd5cc23"
