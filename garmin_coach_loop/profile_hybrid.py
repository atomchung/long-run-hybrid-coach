"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.19"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "23fb888be106695a74cb8eec12046a6010b7cc48455017a61ec1ad3545151135"
INSTRUCTIONS_SHA256 = "b3114afd3c7128afdd3d634e9ca6d22c4306ba1f5f53c74a59005e197fd5cc23"
TRAINING_JUDGMENT_SHA256 = "4bd0ab4c23ac6b0d1e8ab66f1ac2d747c4f961b8b647af57be642c43fe2a5005"
