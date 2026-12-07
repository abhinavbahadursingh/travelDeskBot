"""The first five pilgrimage packages (Phase 1). Loaded by scripts/seed_packages.py.

No prices here, on purpose: the planner prices each trip live. Every religious or
timing claim is marked TODO-VERIFY for a person to check before launch; the
temple times themselves live in plan/sights.py with their sources.

Char Dham is seasonal and inactive (needs multi-city planner). Its dates are set each
year from the temple committee's announcement; the ones below are placeholders from
"roughly May–November".
"""

from __future__ import annotations

SEED: list[dict] = [
    {
        "slug": "varanasi-kashi-vishwanath-ganga-aarti",
        "title": "Varanasi: Kashi Vishwanath and the Ganga Aarti",
        "destination": "Varanasi",
        "type": "pilgrimage",
        "nights": 2,
        # TODO-VERIFY: Oct–Mar as the best months (summer heat, monsoon floods at the ghats).
        "best_months": [10, 11, 12, 1, 2, 3],
        "planner_request": (
            "2 nights in Varanasi: Kashi Vishwanath darshan, evening Ganga aarti at "
            "Dashashwamedh Ghat, sunrise boat ride"
        ),
        "planner_settings": {
            "stay_near": "the ghats",
            "stay_style": "mid",
            "pace": "relaxed",
            "food": "vegetarian",
        },
        "tags": {
            "inclusions": ["flights", "stay", "day-by-day plan", "temple visit", "ganga aarti", "boat ride"],
            "amenities": ["near the ghats"],
            "meal_plan": ["vegetarian"],
            # TODO-VERIFY: the old city's lanes to the temple are narrow and walked on foot.
            "accessibility": ["lots of walking"],
            "season": ["winter"],
        },
        "summary": (
            "Two unhurried days in the old city: darshan at Kashi Vishwanath, the evening "
            "aarti on the river, and the ghats from a boat at first light."
        ),
    },
    {
        "slug": "tirupati-venkateswara-darshan",
        "title": "Tirupati: Sri Venkateswara darshan at Tirumala",
        "destination": "Tirupati",
        "type": "pilgrimage",
        "nights": 2,
        # TODO-VERIFY: Sep–Feb as the best months (cooler; peaks around Brahmotsavam).
        "best_months": [9, 10, 11, 12, 1, 2],
        "planner_request": (
            "2 nights in Tirupati: Sri Venkateswara darshan at Tirumala with time for the queue, "
            "and the Padmavathi temple at Tiruchanur"
        ),
        "planner_settings": {
            "stay_near": "Tirupati town",
            "stay_style": "mid",
            "pace": "relaxed",
            "food": "vegetarian",
        },
        "tags": {
            "inclusions": ["flights", "stay", "day-by-day plan", "temple visit"],
            "amenities": ["hill road transfer"],
            "meal_plan": ["vegetarian"],
            # TODO-VERIFY: darshan queues can take many hours without a timed ticket.
            "accessibility": ["long queues"],
            "season": ["winter", "festival season"],
        },
        "summary": (
            "Fly into Tirupati, go up the hill to Tirumala for darshan, and visit the "
            "Padmavathi temple below. Darshan tickets are booked on TTD's own site; plan "
            "your days around the slot you get."  # TODO-VERIFY: TTD sells darshan slots online
        ),
    },
    {
        "slug": "amritsar-golden-temple",
        "title": "Amritsar: the Golden Temple and langar",
        "destination": "Amritsar",
        "type": "pilgrimage",
        "nights": 2,
        # TODO-VERIFY: Oct–Mar as the best months (summer heat).
        "best_months": [10, 11, 12, 1, 2, 3],
        "planner_request": (
            "2 nights in Amritsar: the Golden Temple at dawn and after dark, langar, "
            "Jallianwala Bagh, Attari–Wagah border ceremony"
        ),
        "planner_settings": {
            "stay_near": "the Golden Temple",
            "stay_style": "mid",
            "pace": "balanced",
        },
        "tags": {
            "inclusions": ["flights", "stay", "day-by-day plan", "temple visit", "langar", "border ceremony"],
            "amenities": ["walk to the temple"],
            "meal_plan": ["vegetarian", "langar"],
            # TODO-VERIFY: heads covered and shoes off inside the temple complex.
            "accessibility": ["head covering required"],
            "season": ["winter"],
        },
        "summary": (
            "Stay within walking distance of the Golden Temple, see it at dawn and lit up at "
            "night, eat at the langar, and end a day at the border ceremony."
        ),
    },
    {
        "slug": "shirdi-sai-baba",
        "title": "Shirdi: Sai Baba darshan and aarti",
        "destination": "Shirdi",
        "type": "pilgrimage",
        "nights": 1,
        # TODO-VERIFY: Oct–Mar as the best months.
        "best_months": [10, 11, 12, 1, 2, 3],
        "planner_request": (
            "1 night in Shirdi: darshan at the Sai Baba Samadhi Mandir, an evening aarti, "
            "Dwarkamai and Chavadi"
        ),
        "planner_settings": {
            "stay_near": "the Samadhi Mandir",
            "stay_style": "mid",
            "pace": "relaxed",
            "food": "vegetarian",
        },
        "tags": {
            "inclusions": ["flights", "stay", "day-by-day plan", "temple visit", "aarti"],
            "amenities": ["walk to the temple"],
            "meal_plan": ["vegetarian"],
            "accessibility": ["short walks"],
            "season": ["winter"],
        },
        "summary": (
            "A short, simple trip: darshan at the Samadhi Mandir, an evening aarti, and the "
            "places in town linked to Sai Baba's life."
        ),
    },
    {
        "slug": "char-dham-yatra",
        # Not offered yet: needs multi-city planner. The planner plans one destination at a
        # time; Char Dham is four shrines on a 10-night road trip. Keep the row; set
        # is_active back to True once the planner can lay out several stops.
        "is_active": False,
        "title": "Char Dham Yatra: Yamunotri, Gangotri, Kedarnath, Badrinath",
        "destination": "Char Dham",
        "type": "pilgrimage",
        "nights": 10,
        # TODO-VERIFY: May–Jun and Sep–Oct as the best months (Jul–Aug monsoon landslides).
        "best_months": [5, 6, 9, 10],
        # TODO-VERIFY: placeholders for "roughly May–November". Set each year to the dates the
        # temples' committees announce (the four shrines open and close on different days).
        "seasonal_open": "2027-05-01",
        "seasonal_close": "2027-11-10",
        "planner_request": (
            "10 nights Char Dham Yatra by road from Dehradun: Yamunotri, Gangotri, Kedarnath, "
            "Badrinath, and the Ganga aarti at Haridwar"
        ),
        "planner_settings": {
            "stay_style": "mid",
            "pace": "relaxed",
            "food": "vegetarian",
        },
        "tags": {
            "inclusions": ["flights", "stay", "day-by-day plan", "temple visit", "ganga aarti"],
            "amenities": ["mountain road trip"],
            "meal_plan": ["vegetarian"],
            # TODO-VERIFY: Yamunotri and Kedarnath are reached on foot (or pony, palki, helicopter
            # for Kedarnath); all four are at high altitude.
            "accessibility": ["high altitude", "long treks"],
            "season": ["summer", "autumn"],
        },
        "summary": (
            "The four Himalayan shrines in one trip, by road from Dehradun. Open only part of "
            "the year; the yatra needs registration with the Uttarakhand government before "
            "you go."  # TODO-VERIFY: registration requirement
        ),
    },
]
