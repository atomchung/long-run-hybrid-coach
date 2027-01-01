# PacePal Run, the data field for Long Run Hybrid Coach

A Connect IQ data field for the full Coach connector and the ChatGPT Plugin. Add **PacePal Run** to a data screen of a
running activity, as a one-field page. While the timer runs it sends a sample about every five
seconds through Garmin Connect on the phone, so the Coach can recap the run as soon as the
watch stops, without waiting for Garmin → Intervals.icu. What it sends and how long it is
kept: [docs/ops/watch-run-recap.md](../../docs/ops/watch-run-recap.md).

## Treadmill and indoor running

Add a one-field page separately in **Treadmill** or **Indoor Run** on the watch.
Speed and distance come from the watch. Calibrating at save can change the final
distance after the flags have already appeared. The field does not read belt incline.
When the watch identifies either indoor profile, it shows measured splits, traces,
rep paces or run/walk totals without a verdict, advice or a RunLog entry. Metrics,
animation, Garmin recording and paired Coach uploads continue as usual.
The Coach receives live estimates, not the later distance correction.

## What the field shows

The activity page shows running measurements and graphics. Before the timer starts, its banner identifies the paired coach or shows pairing progress. Press stop for a summary, even on a short run. Longer outdoor runs can also include coaching feedback.

- **Top arc:** the heart-rate zone, in five colours from the athlete's own Garmin zones
  (`UserProfile.getHeartRateZones`, which is why the manifest asks for the `UserProfile`
  permission). Only the current zone is lit.
  In a workout step with a heart-rate or pace range, the arc shows that range instead
  (`StepTarget`): the target in the middle in green, too easy on the left in blue, too hard on
  the right in red, a cream mark at the reading and the range's two ends as numbers. The step
  comes from `Activity.getCurrentWorkoutStep`, which Garmin documents as closed to data fields
  although published fields read it; a watch that refuses, and a step with another or no
  target, keeps the zones. Confirmed on a Forerunner 570 only.
- **Numbers:** heart rate the largest, then pace, timer time and distance under a grey shoe,
  stopwatch and map pin; the heart is the only coral mark. Units follow the watch's
  settings. The three share one size, the largest in which each fits its cell
  (`Face.rowFont`: 120 of the 454 design units for pace and distance, 146 for time, 7 clear
  of each rule), so a timer past the hour (h:mm:ss, every digit the same size) makes all
  three smaller instead of running into the other two. They are drawn in the watch's own
  Roboto Condensed (`Graphics.getVectorFont`), which fits more height into a cell than the
  system fonts; a watch without that face gets the system fonts. On a Forerunner 570 47 mm
  the digits are about 79 px for heart rate, 47 for the row under the hour and 36 past it.
- **Bottom strip:** the mascot runs while its scene scrolls past. The ground moves 20 design
  pixels per metre run, so the scene keeps the runner's real speed and stops when they stop;
  farther layers move a fraction of that. The cyclops has one look whatever the heart rate
  (the zone is on the arc).
  - **Running:** a trail in the PacePal watch face's style: one ground line, far hills
    and pines as flat dark silhouettes, stones and grass passing at the ground's speed. The mascot walks below 80% of
    the run's median moving cadence (the `live_run.py` rule), stands when not moving, and
    sits while the timer is paused.
  - **A scene per kilometre:** on every run that is not an interval workout, each whole
    kilometre (mile on an imperial watch) moves the cyclops on to the next scene and form,
    at any pace: the trail, the scooter in a street, the box car on a road, the cape among the
    stars, then the trail again. The change comes once the cheer is over and the flag has left
    the page. It gets off the scooter or out of the car to cheer, and to walk or stand for
    three seconds or more; among the stars it keeps floating. It sits through a pause.
  - **Speed forms (`Ride`):** in an interval workout the same forms come only with the fast
    parts (`LiveCoachField.fastStep`), so other running never rewards speeding up. Once the
    current or next step identifies an interval, the run stays in interval mode to the end.
    The field can only see two steps. It recognizes an ordinary active step followed by
    recovery or rest when that active step becomes current. Faster than this
    run's own median for a while, the cyclops rides, one level at a time: 6% faster a kick
    scooter in a street, 12% a cardboard box car on a road, 20% rising with a cape among the
    stars. The level is decided from the average
    speed of the last 15 running seconds against the median of every running second so far,
    once a minute of running has set that median; a second above 1.5 times the median counts
    as 1.5 times it, so a GPS spike does not start a form. Each level plays at least 20
    seconds before the next decision, and leaving one takes the average three points below
    what entering it took, so a pace on a threshold does not flicker. Walking or a pause ends
    a form at once; a second or two without a speed does not, three do.
  - **Changes:** the next scene comes in from ahead over two seconds, the way the watch face
    brings in its next place, and the form changes as its edge passes the cyclops. Rising
    into the stars, the road falls away below; coming down, it rises back.
  - **Kilometre flags:** a flag for each whole kilometre (mile on an imperial watch) scrolls
    in and turns gold as it passes, in an interval workout only on the trail, and the
    mascot cheers for five seconds. A
    field that starts mid-run counts the distance already run as passed, so it does not
    cheer for it.
  - **Workout steps:** the gold down arrow shows the current step's remaining time
    or distance. The white arrow shows the next step's full duration or distance
    when known and space allows. The numbers use the activity timer and watch distance
    at workout start and step boundaries, so progress is approximate. A field opened
    mid-step waits for a boundary. Open steps and unavailable values have no countdown.
    Celebrations take priority. Each completed step shows a cream stamp. When the step count reaches
    the `planned_steps` an upload receipt reported, a gold check with confetti shows instead.
- **After the stop button:** the recap page (`RunRecap` decides, `RecapPage` draws), in the
  watch's language (Traditional Chinese or English). It uses this run's readings only: no
  phone, account, history or AI. Auto Pause does not open it, and starting the timer closes it.
  - The first five seconds show timer time, distance, average pace, heart rate and
    cadence in steps/min. Averages for pulse and cadence come from the watch. Pace
    uses timer time divided by distance and follows the pace unit setting. Missing
    values show dashes. When a comparison is available, it follows for ten seconds
    and then the summary returns. Short runs keep the summary on screen.
  - On the outdoor detail page the first line is what the readings show, the second one thing to do next time. A verdict
    whose next step does not follow from the same numbers has no second line.
  - **Reps** (three or more laps or workout steps at least 15% faster than both neighbours):
    each rep's pace; the first too fast, a fade at the end, faster as they went, even, or
    uneven.
  - **Walking** (35% of the time or more): running and walking time, no advice.
  - **Steady runs** (eight minutes of running or more after the first five): the two halves'
    pace and heart rate, with walking and stops left out. A second half 3.5% slower with a
    heart rate that did not come down is a fast start, unless the halves' climb differs by
    more than 10 m per kilometre; the same pace with a heart rate 7 bpm higher got harder.
    These thresholds are first settings and are not validated.
  - Missing ascent during the comparison suppresses steady-run advice.
  - Each finished outdoor run with a detailed recap leaves one short record in the watch's storage (`RunLog`, the last 30),
    for a later version to compare with. It is not sent anywhere.
- **Unreadable heart rate:** "--" and a dark arc.
- **Smaller slots:** heart rate with a zone bar, and the mascot where it fits.
- **Before the run:** pace, time and distance all read zero, so that row can show something
  else. A paired field shows the selected product and, when available, the masked email on two lines, the
  part before the `@` and the domain. Unpaired, it shows a code pasted in its settings and
  how redeeming it went on two lines, or, with "Show pairing code on the watch" on, its own
  pairing code on one; otherwise the zeros.
- **Upload status:** shown only when it fails. A crossed-out link appears after 30 seconds
  of failed uploads.

The data field redraws once a second (`View.onUpdate`); `WatchUi.animate`, layers and timers
are not available to data fields, so every animation runs at one frame a second. The
mascot sprites in `resources/drawables/sprites/` are drawn by `render_sprites.cjs` from the
PacePal watch face's own cyclops code (`tools/cyclops` in its repository), on a 454-pixel
screen, and scaled per device by the resource compiler (`scaleRelativeTo="screen"`). The scenes
are drawn in code (`source/Scene.mc`).

## Pairing

Nothing secret is in a build. The field's settings in the Connect IQ app (the watch,
PacePal Run, Settings) list, read-only, where to sign up for Intervals.icu, the connector
URL to add in an AI chat and the full setup steps (`resources/settings/`; a property's
stored value outlives a new build, so a changed address would reach only new installs),
then "Pairing code" and "Show pairing code on the watch", and last, read-only, the version
on the watch: the field saves its own version there each time it starts
(`source/AppVersion.mc`, stamped by `build.py --version`), because the store page names the
newest version uploaded, not the installed one. Both ways of pairing end in the
same credential, which can only upload that account's runs and is kept in
`Application.Storage`.

Unpaired, the field shows nothing about pairing unless asked: no code, no dots and no
crossed-out link, before or during a run, and it sends no request. Installing it for the
look alone asks nothing of anyone.

- Paired, before the timer starts, the field names Full or Plugin beside the account when a label is available. A
  refused switch shows the product still paired and “Code refused”. During the
  run it shows nothing about the upload unless uploads have failed for 30 seconds.
- Pairing another watch to the account retires the old one: its next upload is refused
  (401), and the field forgets that credential. To change account or product, paste a new code from
  the desired coach in the same Connect IQ setting and open Run before the next activity.
  An unsuccessful switch leaves the current pairing in place.
- Removing the field from the data screens, or uninstalling it, stops everything.

### From the phone's settings (the usual way)

The athlete asks Coach to connect the watch without a code; `connectWatch` returns one,
which they paste into the field's settings in the Connect IQ app ("Pairing code"). The
field's background service (`source/PhonePairing.mc`) redeems it at
`/v1/watch/pairings/redeem` and stores the credential and masked email where the code on
the watch would. An eight-character code goes to the full Coach. A Plugin code starts
with `P-`; the phone may omit the hyphen. Only the eight-character body goes to the Plugin. Each code is sent to one
configured origin. After a switch, the next run starts with a new upload session.
It does so whether "Show pairing code on the watch" is on or not.

- A setting that arrives while Run is closed wakes nothing, so the service looks on a
  timer: every 5 minutes for the first hour after the field is installed or updated or a
  new code is seen, then every 30 minutes until a week after that. Opening Run unpaired
  adds an hour of 5-minute looks and does not extend the week. A paired field schedules a
  look when Run opens with a fresh code; otherwise it leaves the timer off. It needs
  the Background permission.
- A value outside the full or Plugin code format is
  never sent; a code the server answered is not sent again.
- Unpaired with a code in the settings, the row of zeros shows the code's first four
  characters with the rest masked (`M2N3 ****`: the code alone redeems for the account's
  credential, and a problem is reported with a photo of this row) and, on the second line,
  when the service first saw it, when it last asked and what came back: `no` refused, a
  number the request's status (`-104` no phone, `404` a server without the route, `429`
  the server's ceiling, tried again on the next look). `--:--` until the service has seen
  it. Once refused, `no` ends the second line, or, with the code on the watch switched on,
  the first line is the field's own code again and `no` sits next to the pasted code: the
  athlete asks the conversation for a new code and pastes that.

### With the code on the watch

"Show pairing code on the watch" (`source/CodeSetting.mc`), in the phone's settings or on
the watch in the field's settings from Run's menu (`AppBase.getSettingsView`), turns this
way on. Before a run starts, the field asks the full Coach server for a code and shows it in
large type where pace, time and distance will be, for example `K7P4 QX9A`. The athlete
tells the Coach in their AI chat "connect my watch K7P4QX9A" (連接我的手錶 K7P4QX9A), and the
`connectWatch` tool binds the code to the account of that conversation. The field, polling
every five seconds with a secret only it holds, then receives the credential and shows the
account's masked email in the same row on two lines (a link icon by the trail when the
provider gave no address). The conversation's reply names the account's full email, read
then and not stored, so the athlete can confirm the account there.

- A code lasts ten minutes and works once. The field shows at most six codes, about an
  hour, each time the activity opens, then a crossed-out link until the next time. Three
  dots show while it asks for a code. Without the phone it keeps retrying, with growing
  waits. During a run it shows the crossed-out link instead of a code.
- Paired either way, the field turns the switch off again, so a credential the server
  refuses later does not bring the code back unasked. Only the foreground can: a
  background process cannot save a property, so after a pairing redeemed while Run was
  closed the switch goes off the next time Run opens.

## Build

Install the [Connect IQ SDK](https://developer.garmin.com/connect-iq/sdk/) and the device
profiles with SDK Manager. `monkeyc` needs Java; SDK Manager's own runtime works:
`export JAVA_HOME="$HOME/Library/Application Support/Garmin/ConnectIQ/Toolchains/temurin-17-jre/Contents/Home"`.
Point `CIQ_SIGNING_KEY` at a DER signing key outside any Git checkout. The Store package
must be signed with the developer account's own key, and every later update with the same
one: keep that key backed up. Commands below run from this directory.

```sh
mkdir -m 700 -p "$HOME/Library/Caches/CoachFieldBuilds"
# Sideload binaries for the Forerunner 570 (both sizes), against production
python3 -B build.py --output-dir "$HOME/Library/Caches/CoachFieldBuilds"
# Against test deployments (omit --plugin-server to disable the Plugin route)
python3 -B build.py --server https://staging.example.com --plugin-server https://plugin-staging.example.com --output-dir "$HOME/Library/Caches/CoachFieldBuilds"
# The Connect IQ Store package for every listed watch
python3 -B build.py --package --output-dir "$HOME/Library/Caches/CoachFieldBuilds"
# A beta package for the Forerunner 570 only (--device picks others); raise --version each upload
python3 -B build.py --beta --version 1.0.1 --output-dir "$HOME/Library/Caches/CoachFieldBuilds"
# Check the manifest's watches against the installed device profiles
python3 -B build.py --output-dir "$HOME/Library/Caches/CoachFieldBuilds" \
  --check-devices "$HOME/Library/Application Support/Garmin/ConnectIQ/Devices"
```

A sideload build writes `Coach.prg` per device; copy the one for your watch into
`GARMIN/APPS` over USB. `--device` (repeatable) picks other watches. Resending the same
file replaces the app and keeps it in the data screen it was placed on.

A beta (`--beta`) is a Connect IQ Store entry only the developer's account sees: no review,
updated as often as needed, and installed and updated from the phone instead of over USB.
Garmin keeps it apart from the released app, so it has its own fixed app id (`BETA_APP_ID`
in `build.py`) and its name ends in "Beta"; the watch treats it as a different field, so it
is placed on a data screen once, and paired once: its pairing is stored per app, so it shows
a new code even when a sideloaded copy was paired. Upload `CoachBeta.iq` with "Beta App"
checked, signed with the same key every time, and with a higher `--version` than the last
upload. The released app keeps the store app id and goes through review.

The manifest lists every watch whose profiles run data fields at API level 5.0 or later
(the first level that lets a data field send from the foreground) with at least 64 KB of
memory for them (Instinct 3 Solar and Instinct E give 32 KB): 73 profiles in SDK
9.3.0, none of them bike computers or handhelds. On API 5.2 and later, the manifest's
activity filter for running lets the install offer the field for runs. Only the Forerunner 570 has run
it on a real device.

### Before every upload: run it on each class of watch

```sh
python3 -B check_devices.py --output-dir "$HOME/Library/Caches/CoachFieldBuilds/device-check"
```

A build that compiles for a watch can still crash on it, so `build.py --package` and `--beta`
refuse until this has passed on the same source. It groups the listed watches by screen size,
screen type, vector fonts and data field memory, and on one watch per class runs the unit
tests and the demo run, through its last scene, in the simulator. A crash, a demo that stops early or too little
free memory fails the class. `--list` prints the classes; `--device` checks only the named
watches and records nothing. Look through the screenshots it leaves: it does not judge how a
screen looks. It uses the simulator through `ciq-sim`, which every project on this Mac shares.

The demo hurries between the seconds it photographs. A second without a picture fails the watch.
While the screen is locked no picture can be taken: the check waits, and lets others use the
simulator meanwhile. The watch is drawn in the simulator's language (Settings > Language): fonts
and text widths differ between English and Chinese.

To look at one screen while working on it, name the watch and the seconds of the demo
(`demo/DemoField.mc` lists what happens when; see the indoor summary at 149, comparison at 156 and outdoor details at 146, 162 and 170):

```sh
python3 -B check_devices.py --output-dir "$HOME/Library/Caches/CoachFieldBuilds/look" --device fr57047mm --shots 146,170
```

A watch that cannot pass comes out of `manifest.xml`. The simulator does not reproduce the
Connect IQ Store's own compatibility check, so an install the Store refuses needs the
athlete's phone, screenshot and firmware version.

### Releasing a version, in order

1. **Merge first.** Release only the source on `main`. Read the live version on the
   dashboard and pick a higher number; a number is never reused for different code.
2. **Run the simulator check** above on that source. Every class has to pass, and someone
   looks at the screenshots of every class. Keep the Mac awake and plugged in.
3. **Wear the beta.** Upload it, run with it, then build the store package with the same
   number. Going to the store without a beta worn on a watch is the owner's decision, each
   time; say so in the release report.
4. **Build the store package** with `--package --version X.Y.Z` and the store signing key, in
   the background (about 2.5 hours), into a directory of its own.
5. **Upload it without the beta box.** Before Submit, read the result Garmin shows: the app id
   in `manifest.xml`, `Signature: Verified`, the version, and the list of watches. Compare the
   list with the manifest: a watch that went missing loses its updates. Validation takes up to
   a minute; leaving the page cancels it. Judge the page by a screenshot: its text always holds a
   hidden "maintenance mode" dialog.
6. **Write What's New in both languages**, then read both fields back before Submit. It shows
   on the store page at once, before the new version does.
7. **Read the state back.** The update form's "Latest app version" says Garmin has the upload.
   Only the version on the public page says athletes get it. Until that changes, report the
   release as submitted, not as live.

The simulator check passing says the field runs once installed. It says nothing about a
report that the Store calls a watch incompatible. For one of those, check the watch is in
`manifest.xml`, in the uploaded package and on the store page's Compatible Devices tab. If it
is in all three, ask for a screenshot of the message, the watch's firmware, the phone's model
and system version, and the version of the Connect IQ app.

## Upload behavior

The source reads current heart rate (bpm), cadence (Garmin's raw rpm) and speed (m/s) from
`Activity.Info`. Missing readings stay JSON null. Running samples also carry the timer,
distance, altitude, ascent, descent, power and completed step count; no location. Each
sample carries `session_id`, a zero-based sequence number, UTC epoch observation time in
whole seconds, and session state. Paused and ended events carry null heart rate, cadence and
speed, and the totals at the stop (timer, distance, ascent, descent, completed steps), which
the recap prefers over the last running sample.

Manual stop and Auto Pause keep the session ID. Restart or resume takes a fresh sample.
Ending or resetting the activity sends an ended event; the next run gets a new ID. Pending
running requests are cancelled when the timer stops; cancellation is best effort, so the
server still enforces sequence ordering. One request is outstanding at a time, gets 20
seconds, and failures back off for 5 to 30 seconds. Only control events retry, keeping
their original timestamps, for at most 30 seconds.

A 2xx JSON receipt with a matching session ID, sequence number and `status` of `accepted`
or `duplicate` marks delivery. `ignored`, malformed receipts and other failures leave the
sample unconfirmed.

For a structured workout, the field counts Garmin's workout-step-complete callbacks from
the workout-start callback and sends the count as `steps_done`. The count does not
identify the current step or the workout.

The receipt of an accepted running sample carries `planned_steps`: the step count of
today's delivered Coach running workout, or null. The field keeps the first number it gets
for the run and shows the gold check when its own count reaches it. A different workout, or
a day with two Coach runs, shows stamps only.

## Simulator and device checks

```sh
python3 -B build.py --test --output-dir "$HOME/Library/Caches/CoachFieldBuilds"
connectiq
monkeydo "$HOME/Library/Caches/CoachFieldBuilds/fr57042mm/CoachTest.prg" fr57042mm -t
# A scripted 172-second run that loops: the code (shown whatever the setting says), the
# paired account, the timer passing the hour, every speed form up and back down (on a short
# clock, with the median fixed), zones 2 and 5, a km flag, a stamp, the gold check, walking,
# a pause, no heart rate and the recap page for four made-up runs. It never uses the network, so it is also the way to take store
# screenshots.
python3 -B build.py --demo --device fr57047mm --output-dir "$HOME/Library/Caches/CoachFieldBuilds"
monkeydo "$HOME/Library/Caches/CoachFieldBuilds/fr57047mm/CoachDemo.prg" fr57047mm
```

Tests replace the network and storage with in-memory captures. On a paired watch, check
samples before and after manual pause, Auto Pause, save and the next run; a missing sensor
value; the phone disconnecting and reconnecting; and a locked iPhone. Compare raw running
cadence with the native display before trusting steps per minute.

[Garmin DataField](https://developer.garmin.com/connect-iq/api-docs/Toybox/WatchUi/DataField.html) · [Activity measurements](https://developer.garmin.com/connect-iq/api-docs/Toybox/Activity/Info.html) · [Communications](https://developer.garmin.com/connect-iq/api-docs/Toybox/Communications.html#makeWebRequest-instance_function)
