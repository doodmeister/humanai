"""Work notes shaped like a real install (finding 10 of the 2026-12-23 review, decisions.md #81).

The shared fixture corpus (`humanai.eval.fixtures.retrieval`) has short single facts, many with a structured value and
linked names. Notes that assistants really save are longer (300 to 700 characters, three sentences or more, mostly with
numbers and paths), overlap a lot because they describe the same work day after day, are mostly `episodic`, all have
importance 0.5, and have no structured value and no linked name. Only those proportions were taken from a real install.
Every text here is invented: a greenhouse controller called Heron, and its owner.

Questions and labels were written before the first run. The session summaries were added after it, because without them
the notes overlapped less than real ones do. Never change a label to make a test pass; add cases instead.
"""
E, S, P = "episodic", "semantic", "procedural"

# key, day, kind, scope, text
NOTES = [
    ("sensor-bus", 1, E, "project",
     "Replaced the polling loop in `heron/sensors/bus.py` with interrupts. The old loop read all 14 probes every 200 ms "
     "and kept one CPU core at 35%; the new one idles at 2%. Two probes on the north bench still report twice after a "
     "power cut, so the driver drops a second reading that arrives within 50 ms. Tests: 48 passed."),
    ("probe-range", 1, S, "project",
     "The soil probes report 0 to 1023, not percent. A dry bed reads about 610 and a bed just after watering about 280, "
     "so a LOWER number means wetter soil. The conversion lives in `heron/sensors/scale.py` and is the only place that "
     "may turn raw counts into percent; two bugs came from doing it a second time in the dashboard."),
    ("valve-stuck", 2, E, "project",
     "Valve 3 stayed open for 40 minutes on Tuesday night and flooded the seedling tray. Cause: the close command was "
     "sent while the relay board was rebooting, and nothing checked that it had worked. The controller now reads the "
     "flow meter 5 seconds after every close and repeats the command up to 3 times before it raises an alarm."),
    ("db-choice", 2, S, "project",
     "Decision: readings go into SQLite on the controller itself and are copied to the workshop server once a night. A "
     "time-series server was considered and turned down, because the greenhouse loses its network connection several "
     "times a week and the controller has to keep working through that. Revisit if we pass 50 probes."),
    ("nightly-copy", 3, E, "project",
     "Set up the nightly copy of the readings with `scripts/push_readings.sh`, started at 02:15 by cron. It sends only "
     "rows newer than the last acknowledged id, so a missed night is caught up on the next one. First full copy: 1.2 "
     "million rows in 6 minutes. The log is `/var/log/heron/push.log`."),
    ("alarm-route", 3, S, "project",
     "Alarms go out as text messages through the modem on the controller, not by e-mail. E-mail failed twice because the "
     "network was down at the same moment as the fault. Only three alarms may wake somebody at night: a valve that does "
     "not close, air below 4 degrees, and no reading from any probe for 10 minutes."),
    ("fan-control", 4, E, "project",
     "Tuned the roof fans. They now start at 27 degrees and stop at 24; with the earlier 1 degree gap they switched on "
     "and off about 60 times an hour. Changed in `config/climate.toml`, keys `fan_on` and `fan_off`. After one warm "
     "afternoon the log shows 4 starts, and the air stayed under 29 degrees."),
    ("calibration", 4, P, "project",
     "To calibrate a soil probe: 1) dry it and note the raw count in air, 2) put it in a glass of water up to the line "
     "and note the count again, 3) enter both in `config/probes.toml` under the probe's serial number, 4) run `heron "
     "check-probes` and make sure the line for that probe says ok. Do this once a season, and after moving a probe."),
    ("dash-slow", 5, E, "project",
     "The dashboard took 9 seconds to open the monthly chart. The page asked for every single reading, about 400,000 "
     "points. It now asks for hourly averages when the range is longer than 3 days, and the same chart opens in 0.4 "
     "seconds. The averages come from a table that a trigger keeps up to date. Tests: 61 passed, 1 skipped."),
    ("dash-login", 5, S, "project",
     "The dashboard has no login of its own. It listens only on the workshop network (192.168.40.0/24), and access from "
     "outside goes through the VPN. The owner accepted that anybody on the workshop network can see the readings, but "
     "opening a valve from the dashboard asks for the 6 digit code from the control cabinet."),
    ("power-loss", 6, E, "project",
     "Tested a power cut by pulling the plug 10 times while the controller was writing. No reading was lost apart from "
     "the one in progress, and the database opened cleanly every time. Start-up takes 38 seconds, of which 25 are the "
     "modem. During that time the valves are closed by the relay board's own default, which is what we want."),
    ("winter-mode", 6, S, "project",
     "Winter mode runs from 1 November to 15 March. It waters every bed once every 4 days instead of daily, keeps the "
     "roof closed whatever the temperature, and lets the heater hold 8 degrees. It is switched by date in "
     "`heron/seasons.py`; nobody has to remember to turn it on, and there is a manual override for one day."),
    ("heater-bill", 7, E, "project",
     "Compared the heater's use for two weeks: 212 kWh with the bubble wrap on the north wall against 305 kWh without "
     "it, at nearly the same outside temperatures. The wrap stays up. The numbers are in `docs/heating.csv`; the meter "
     "was read by hand at 08:00 because the heater has no digital output."),
    ("relay-board", 7, E, "project",
     "The relay board reboots when both pumps start within the same second, because the supply drops to 4.3 volts. As a "
     "stopgap the pumps now start at least 3 seconds apart (`pump_stagger_s`). The real repair is a stronger power "
     "supply, 5 volts at 6 amps; the present one gives 3 amps. The part has not been ordered yet."),
    ("release-020", 8, E, "project",
     "Released version 0.20 to the controller. Contents: interrupt driven sensors, the valve check and the wider fan "
     "gap. Updated over the VPN with `make deploy HOST=greenhouse`, which keeps the previous version in `/opt/heron.old`. "
     "Watched it for an hour afterwards: no alarm, memory steady at 71 MB. Tests: 74 passed."),
    ("rollback", 8, P, "project",
     "To go back to the previous version on the controller: `ssh greenhouse`, then `sudo heron-switch old`. It swaps "
     "`/opt/heron` and `/opt/heron.old` and restarts the service, which takes about 45 seconds. The database is not "
     "touched, so this only works while the newer version has not changed the tables."),
    ("table-change", 9, E, "project",
     "Added a column for the probe's battery voltage. The change to the tables is in `migrations/0007_battery.sql` and "
     "runs at start. Old versions ignore the column, so going back still works. Checked with a copy of the real database "
     "of 1.4 million rows: the change took 2 seconds."),
    ("battery-life", 9, S, "project",
     "The wireless probes run on two AA cells, which last about 7 months at one reading a minute. Below 2.4 volts the "
     "radio becomes unreliable before the readings do, so gaps in the data are the first sign. The dashboard marks a "
     "probe yellow under 2.5 volts. Rechargeable cells do not work here: they start at 2.4 volts."),
    ("bed-names", 10, S, "project",
     "Beds are numbered from the door, left side odd and right side even, so bed 1 and bed 2 are nearest the door. The "
     "old labels A to F still appear in readings from before May and are translated in `heron/beds.py`. Bed 7 does not "
     "exist: the water tank stands there."),
    ("tomato-plan", 10, S, "project",
     "Tomatoes grow in beds 3 and 5, cucumbers in bed 4, and the seedlings stand on the north bench. Tomatoes get water "
     "at 06:00 only, never in the evening, because wet leaves overnight brought mildew last year. Cucumbers are watered "
     "at 06:00 and 14:00."),
    ("flaky-test", 11, E, "project",
     "`test_pump_order` failed about once in 20 runs. It compared two times that could fall in the same millisecond. The "
     "test now uses the fake clock, and 500 runs in a row passed. Nothing was wrong in the pump code itself. The other "
     "test that sometimes fails, `test_modem_retry`, has a different cause and is still open."),
    ("modem-retry", 11, E, "project",
     "Looked at `test_modem_retry`, which fails on the build machine but never here. The fake modem answers on a port "
     "that is sometimes already taken there. Not repaired yet; the test is listed in `docs/known_failures.md`. The real "
     "modem code retries 5 times with a longer wait each time, and that part has its own passing test."),
    ("build-machine", 12, S, "project",
     "The build machine is the old laptop under the workshop desk, `forge`, with Debian 12. It builds every push and "
     "keeps the last 20 packages in `/srv/packages`. It is switched off at weekends, so a push on Saturday is built on "
     "Monday at 07:00. The owner restarts it by hand when it hangs."),
    ("review-rule", 12, S, "project",
     "Rule from the owner: anything that can open a valve or start a pump needs a second look before it reaches the "
     "controller, however small the change. Changes to the dashboard and the documentation can go straight in when the "
     "tests pass. This followed the flooded seedling tray."),
    ("rain-tank", 13, E, "project",
     "Connected the level sensor in the rain tank. 100% is 1,800 litres. Below 15% the controller changes over to tap "
     "water, and it changes back at 30%, so that a short shower does not make it switch all the time. The first dry week "
     "used 640 litres. The sensor sits 8 cm above the bottom, which the calculation allows for."),
    ("tap-cost", 13, S, "project",
     "Tap water costs 4.10 per cubic metre including the waste water charge. The garden meter is not charged for waste "
     "water, 1.95 per cubic metre, but the greenhouse is not connected to it. Moving the pipe would cost about 380 and "
     "pay for itself in roughly 5 years at last year's use, so the owner decided against it."),
    ("camera-idea", 14, E, "project",
     "Tried a camera above bed 4 to spot mildew early. Pictures twice a day are good enough to see spots of 3 mm, but in "
     "the evening the lamps turn everything pink and the comparison fails. Stopped for now. The pictures and the script "
     "are in `experiments/camera/`; daylight pictures alone might be worth another try."),
    ("docs-move", 14, E, "project",
     "Moved the documentation from the wiki into `docs/` in the repository, 23 pages. The wiki now only points there. "
     "Pictures were scaled down from 180 MB to 22 MB. Two pages about the first controller were left out, since that "
     "hardware is gone. Links were checked with `make docs-check`: 0 broken."),
    ("release-021", 15, E, "project",
     "Released version 0.21 to the controller: battery voltage, the rain tank and hourly averages for long charts. The "
     "update stopped half way the first time, because `/opt` was full; old packages took 3 GB. Removed them by hand and "
     "added a check that refuses to start with less than 500 MB free. Tests: 88 passed."),
    ("disk-space", 15, E, "project",
     "The controller has a 16 GB card, of which 9 GB are used. The readings grow by about 90 MB a month. The largest "
     "part was old packages, now limited to the last two. At this rate the card is full in about 5 years, so nothing "
     "needs to be done. The card itself is worn 6% according to its own counter."),
    ("clock-drift", 16, E, "project",
     "Readings from the night of the 14th were stored one hour off. The controller had started without a network and "
     "took the time from its last shutdown. It now has a clock module with its own battery (DS3231 on the I2C bus), and "
     "it no longer stores readings until the time is known. The wrong rows were corrected: 720 of them."),
    ("time-rule", 16, S, "project",
     "All times are stored in UTC and shown in local time. Watering times in `config/beds.toml` are local time on "
     "purpose, because the plants follow the sun closely enough and the owner thinks in local time. On the night the "
     "clocks go back, a job set between 02:00 and 03:00 runs once, not twice."),
    ("spare-parts", 17, S, "project",
     "Spare parts are in the grey cabinet in the workshop, second shelf: 2 relay boards, 1 modem, 5 probes and a card "
     "with version 0.19 ready to start. The supplier needs 3 weeks for relay boards, so order when only one is left. "
     "Valves come from the garden shop in town and are always in stock."),
    ("style", 1, S, "user",
     "The owner wants short answers with the result first, and the commands to copy in one block. No long explanations "
     "unless asked. When something failed, say so in the first sentence."),
    ("hours", 5, S, "user",
     "The owner works on the greenhouse in the evenings after 19:00 and on Sundays. During the day messages are read "
     "but not answered, so do not wait for an answer before the evening."),
    ("shell", 6, S, "user", "Uses fish as the shell, so scripts need a bash line at the top."),
    ("language", 9, S, "user",
     "Code, comments and commit messages are written in English. Texts on the dashboard are in Dutch, because the "
     "owner's parents use it too when they look after the plants in the holidays."),
    # End-of-session summaries: they touch many topics at once and compete with the note that holds the answer.
    ("sum-02", 2, E, "project",
     "Session end, day 2. Done: found out why valve 3 flooded the seedling tray and made the controller check the flow "
     "meter after every close; settled where the readings are stored; wrote down how raw probe counts turn into percent. "
     "Tests: 52 passed, 1 failed (`test_pump_order`, now and then). Not done: the alarm messages, the nightly copy to "
     "the workshop server, and the fans, which switch too often. Files touched: `heron/valves.py`, "
     "`heron/sensors/scale.py`, `docs/storage.md`. The owner agreed with the plan and wants the alarms next."),
    ("sum-05", 5, E, "project",
     "Session end, day 5. Done: nightly copy of the readings, text message alarms, the fan settings, a page on how to "
     "calibrate a probe, and a dashboard that opens the monthly chart at once. The owner decided who may see the "
     "dashboard and how a valve is opened from it. Tests: 61 passed, 1 skipped. Next: pull the plug a few times to see "
     "what a power cut does to the database, then winter mode. Open question: is the modem fast enough at start-up? "
     "Files touched: `scripts/push_readings.sh`, `heron/alarms.py`, `config/climate.toml`, `web/chart.js`."),
    ("sum-08", 8, E, "project",
     "Session end, day 8. Version 0.20 is on the controller and has run for an hour without an alarm. Also done: the "
     "power cut test, winter mode, two weeks of heater readings compared, and the pumps no longer start together "
     "because the relay board cannot take it. Wrote down how to go back to the previous version. Tests: 74 passed. "
     "Next: show the battery voltage of the probes. Still open from before: the power supply has to be ordered and "
     "`test_modem_retry` fails on the build machine."),
    ("sum-11", 11, E, "project",
     "Session end, day 11. Done: battery voltage in the table and on the dashboard, bed numbers instead of the old "
     "letters, the watering plan for tomatoes and cucumbers, and `test_pump_order` repaired. Looked at the modem test "
     "without finding a repair. Tests: 83 passed, 1 known failure. Next: the level sensor in the rain tank. The owner "
     "reminded me that nothing which moves water goes to the controller without a second look. Files touched: "
     "`migrations/0007_battery.sql`, `heron/beds.py`, `config/beds.toml`, `tests/test_pumps.py`."),
    ("sum-15", 15, E, "project",
     "Session end, day 15. Version 0.21 is on the controller, after a first attempt that stopped half way. Also done: "
     "rain tank with the change to tap water, the documentation moved out of the wiki, the space on the card checked, "
     "and an experiment with a camera that is on hold. Tests: 88 passed, 1 known failure. Next: find out why the "
     "readings from last night are an hour off. The owner asked for the cost of tap water and decided to leave the pipe "
     "where it is. Files touched: `heron/tank.py`, `Makefile`, `docs/`, `experiments/camera/`."),
    ("sum-17", 17, E, "project",
     "Session end, day 17. Done: clock module built in, 720 readings corrected, the rule about local time and UTC "
     "written down, and the spare parts counted. Version 0.21 has now run for two days; the only alarm was a real one, "
     "air at 3.6 degrees at 05:20 with the heater unplugged by accident. Tests: 91 passed, 1 known failure. Next: order "
     "the power supply, then calibrate all probes before spring. Nothing is half finished; the repository is clean and "
     "the last build on `forge` was fine."),
]

# A reminder without a due date: it heads every packet until it is closed.
REMINDER = ("Open items as of day 17: order the stronger power supply for the relay board, find out why the modem test "
            "fails on the build machine, try the camera again in daylight, calibrate the probes before spring, and ask "
            "the garden shop about a second water tank.")

# question, key of the note that answers it
QUESTIONS = [
    ("does a higher soil number mean the ground is wet or dry?", "probe-range"),
    ("why did we not use a real time-series database?", "db-choice"),
    ("what caused the flood in the seedlings?", "valve-stuck"),
    ("which problems are allowed to wake me up at night?", "alarm-route"),
    ("at what temperature do the roof fans switch on?", "fan-control"),
    ("how do I calibrate a probe?", "calibration"),
    ("why was the monthly chart so slow to load?", "dash-slow"),
    ("who can see the dashboard, and is there a password?", "dash-login"),
    ("what happens to the data if the power goes out?", "power-loss"),
    ("how often are the plants watered in winter?", "winter-mode"),
    ("was insulating the north wall worth it?", "heater-bill"),
    ("why must the two pumps not start together?", "relay-board"),
    ("how do I undo a bad update on the controller?", "rollback"),
    ("can I put rechargeable batteries in the probes?", "battery-life"),
    ("where are bed 1 and bed 2?", "bed-names"),
    ("when should the tomatoes get water, and why not in the evening?", "tomato-plan"),
    ("why is my Saturday push not built yet?", "build-machine"),
    ("which changes need a second person to look at them?", "review-rule"),
    ("when does the system use tap water instead of rain?", "rain-tank"),
    ("why did we give up on the camera?", "camera-idea"),
    ("what went wrong while installing 0.21?", "release-021"),
    ("how long until the storage card is full?", "disk-space"),
    ("are watering times in local time or UTC?", "time-rule"),
    ("where do I find a replacement relay board?", "spare-parts"),
    ("which language should texts on the dashboard be in?", "language"),
    ("how should you write your answers to me?", "style"),
]
