"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.12"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "ec0338c27437ecdd31b5b5080a10f561c95c0b373fb6057b0b615d3c8a9e5a29"
INSTRUCTIONS_SHA256 = "cdac096cf859970d602e613b76275e8ab5a8e200f7b275589d7c98ff00ba3dd7"
