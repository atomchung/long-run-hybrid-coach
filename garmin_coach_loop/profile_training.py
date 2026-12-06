"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.21"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 23
TOOL_CATALOGUE_SHA256 = "c5c4098b3f24393e1b3beebbb4fd4c874482ad1613a2dccf94ca5d499d3bbddb"
INSTRUCTIONS_SHA256 = "a4bde1608ecb40079934405455c880b90b1f390132ad9eb93729fbbc9821d5db"
TRAINING_JUDGMENT_SHA256 = "aab4e04bdf574a918900ba7760ab7bd72be56f7c5a1a9154e98065c8ca5341b0"
