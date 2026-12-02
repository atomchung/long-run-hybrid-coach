"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.12"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "fe5e3557613f9c2a1b4e31133cec93c4757cc86e561a5cc86d90a02ec257faf1"
INSTRUCTIONS_SHA256 = "a4bde1608ecb40079934405455c880b90b1f390132ad9eb93729fbbc9821d5db"
