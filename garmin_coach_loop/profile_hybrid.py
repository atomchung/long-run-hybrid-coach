"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.20"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "eb3a4c200365a93b2b5dd8e17ed9a28d0a0b5bde4e82d0a52a58eae75c2466a6"
INSTRUCTIONS_SHA256 = "b3114afd3c7128afdd3d634e9ca6d22c4306ba1f5f53c74a59005e197fd5cc23"
TRAINING_JUDGMENT_SHA256 = "cd5d8a32132f5e82cbd4956e104de42fcacdfece41fc8ae03247cd3c3059a44a"
