"""Release configuration for the full, independently stored coach."""

VERSION = "1.4.19"
HEALTH_DATA = True
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# Disabling acquisition does not narrow an existing full-product grant.
OAUTH_SCOPES_OFF = OAUTH_SCOPES_ON
SUBMISSION_PACKET = "chatgpt-app-submission.json"
TOOL_COUNT = 24
TOOL_CATALOGUE_SHA256 = "9862ee88b684476f604ca4d89e97140011cffe21863fc03dd03416d8b93e6dc3"
INSTRUCTIONS_SHA256 = "30941ab9a62c4799285fe78a6faf756ffca6ca5ea0cb34e8f18a3b6a9b026942"
