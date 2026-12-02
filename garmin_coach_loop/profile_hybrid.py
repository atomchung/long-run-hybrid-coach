"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.16"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "ff7fc94873eb94b912b77493c6ca08e24a8671ab563afb54affcd3c0793456a0"
INSTRUCTIONS_SHA256 = "b3114afd3c7128afdd3d634e9ca6d22c4306ba1f5f53c74a59005e197fd5cc23"
