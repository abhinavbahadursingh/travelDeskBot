import json


def opt(title, total, days):
    return {
        "title": title,
        "summary": "",
        "total_cost_inr": total,
        "cost_breakdown": {
            "transport": total * 0.35,
            "stay": total * 0.35,
            "food": total * 0.2,
            "activities": total * 0.1,
            "other": 0,
        },
        "days": days,
    }


def it(s, e, t, title, place="", cost=0, tm=0):
    return {
        "start": s,
        "end": e,
        "type": t,
        "title": title,
        "place": place,
        "cost_inr": cost,
        "travel_mins_from_prev": tm,
    }


def good_days(city):
    return [
        {
            "day": 1,
            "date": "2027-03-05",
            "base": "bus",
            "items": [
                it(
                    "21:30",
                    "05:30",
                    "transit",
                    f"Overnight Volvo Delhi to {city}",
                    "ISBT Kashmere Gate",
                    2400,
                )
            ],
        },
        {
            "day": 2,
            "date": "2027-03-06",
            "base": city,
            "items": [
                it("06:30", "07:00", "checkin", "Hotel check-in", city),
                it("08:00", "09:00", "meal", "Breakfast"),
                it("10:00", "13:00", "activity", "Mall Road + Gun Hill ropeway", city, 400, 20),
                it("13:15", "14:15", "meal", "Lunch", city, 0, 10),
                it("16:00", "18:00", "activity", "Camel's Back Road sunset walk", city, 0, 15),
                it("20:00", "21:00", "meal", "Dinner"),
            ],
        },
        {
            "day": 3,
            "date": "2027-03-07",
            "base": "home",
            "items": [
                it("08:00", "09:00", "meal", "Breakfast"),
                it("10:00", "13:00", "activity", "Kempty Falls", city, 200, 45),
                it("13:30", "14:30", "meal", "Lunch"),
                it("16:00", "23:30", "transit", f"Volvo {city} to Delhi", "", 2400, 30),
            ],
        },
    ]


good = {
    "brief_id": "M2-001",
    "assumptions": ["Room shared by 2"],
    "flags": [],
    "options": [
        opt("Mussoorie by Volvo", 13500, good_days("Mussoorie")),
        opt("Lansdowne budget", 10500, good_days("Lansdowne")),
    ],
}
# bad: Taj on a Friday, no flag, over budget, overlapping items
bad = {
    "brief_id": "M2-007",
    "assumptions": [],
    "flags": [],
    "options": [
        opt(
            "Agra + Mathura",
            9000,
            [
                {
                    "day": 1,
                    "date": "2027-02-12",
                    "base": "Delhi",
                    "items": [
                        it("06:00", "09:30", "transit", "Drive Delhi to Agra"),
                        it("09:00", "12:00", "activity", "Taj Mahal", "Agra", 2200),
                        it("12:00", "13:00", "meal", "Lunch"),
                        it("14:30", "17:00", "activity", "Krishna Janmabhoomi", "Mathura", 0, 90),
                        it("17:00", "20:00", "transit", "Drive back to Delhi"),
                    ],
                }
            ],
        )
    ],
}
open("tests/mock_plans.jsonl", "w").write(
    json.dumps(good) + "\n" + json.dumps(bad) + "\n" + '{"brief_id":"M2-002","options":"oops"}\n'
)
