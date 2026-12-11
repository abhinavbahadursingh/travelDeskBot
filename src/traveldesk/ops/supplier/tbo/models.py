"""TBO Universal Air API wire models: the ONLY file that knows TBO's field names.

Every other module uses the snake_case attributes below, never a TBO key, so when the raw TBO
docs and sample JSON arrive (docs/tbo/), one pass over this file fixes the wire shapes.

Source of truth so far: docs/tbo/TBO_Flight_API_Analysis.pdf (a 6-page summary). Names that
appear in that PDF are unmarked. Every name, nesting or type that does NOT appear there carries
`TBO-OPEN-QUESTION Q9` (taken from general knowledge of TBO's API, unverified): check each one
against the raw docs. Other question numbers point to docs/tbo/OPEN_QUESTIONS.md.

Conventions
- Amounts are Decimal (the client parses JSON numbers with parse_float=Decimal; never float).
- `extra="allow"`: fields TBO sends that we don't model are kept, not dropped.
- `to_wire()` drops None values. Lists that must never be null (LCC SSR arrays) are set to []
  by the payload builder, so they survive.
- Tests build their mock TBO responses from these models (`Model(...).to_wire()`), never from
  inline dicts, so a fix here flows into the tests.
"""

from __future__ import annotations

import enum
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# --- enums (all values from the PDF unless marked) ---------------------------------------------


class JourneyType(enum.IntEnum):
    ONE_WAY = 1
    RETURN = 2
    MULTI_CITY = 3
    ADVANCE = 4  # Advance Search (PriceRBD)
    SPECIAL_RETURN = 5


class CabinClass(enum.IntEnum):  # FlightCabinClass
    ALL = 1
    ECONOMY = 2
    PREMIUM_ECONOMY = 3
    BUSINESS = 4
    PREMIUM_BUSINESS = 5
    FIRST = 6


class PaxType(enum.IntEnum):
    ADULT = 1
    CHILD = 2
    INFANT = 3


class Gender(enum.IntEnum):
    # PDF Q6: the Book FAQ's "1 Male / 2 Female" list is really Gender. Anything beyond 1/2 is
    # unknown. TBO-OPEN-QUESTION Q6
    MALE = 1
    FEMALE = 2


class ResultFareType(enum.IntEnum):
    # The PDF names 3/4/5 only. The value for a regular fare is unknown, so a regular search
    # sends no ResultFareType at all. TBO-OPEN-QUESTION Q9
    STUDENT = 3
    ARMED_FORCES = 4
    SENIOR_CITIZEN = 5


class TicketStatus(enum.IntEnum):
    FAILED = 0
    SUCCESS = 1
    NOT_SAVED = 2
    NOT_CREATED = 3
    NOT_ALLOWED = 4
    IN_PROGRESS = 5
    ALREADY_CREATED = 6
    PRICE_CHANGED = 8
    OTHER_ERROR = 9


class MiniFareRuleType(enum.IntEnum):
    REFUND = 0
    REISSUE = 1


class TimeSlot(enum.StrEnum):
    """PreferredDepartureTime slots. The PDF gives T00:00:00 for "any" and only the hour (T08,
    T14, T19, T01) for the rest; the full "T08:00:00" form is assumed. TBO-OPEN-QUESTION Q9"""

    ANY = "T00:00:00"
    MORNING = "T08:00:00"
    AFTERNOON = "T14:00:00"
    EVENING = "T19:00:00"
    NIGHT = "T01:00:00"


class ChangeRequestType(enum.IntEnum):  # SendChangeRequest RequestType. TBO-OPEN-QUESTION Q9
    FULL_CANCELLATION = 1
    PARTIAL_CANCELLATION = 2
    REISSUANCE = 3


class CancellationType(enum.IntEnum):  # TBO-OPEN-QUESTION Q9
    NOT_SET = 0
    NO_SHOW = 1
    FLIGHT_CANCELLED = 2
    OTHERS = 3


# Search(SearchType=...) for a reissue search. The PDF says "SearchType=1". The regular value is
# unknown, so a normal search omits the field.
REISSUE_SEARCH_TYPE = 1

# ErrorCode for an expired/invalid TokenId (PDF section 3).
ERROR_TOKEN_EXPIRED = 6


# --- methods ------------------------------------------------------------------------------------


class UrlGroup(enum.StrEnum):
    """Which configured base URL a method goes to (docs/tbo/OPEN_QUESTIONS.md Q2)."""

    SHARED = "shared"  # Authenticate, GetAgencyBalance, Logout
    SEARCH = "search"  # V11: apiv11.tektravels.com/extapi/v1/...
    AIR = "air"  # BookingEngineService_Air
    BOOK = "book"  # BookingEngineService_Air or _AirBook (Q2)
    SECTORS = "sectors"  # tboapi.travelboutiqueonline.com


class Method(enum.StrEnum):
    """Method names from the PDF; each is the last path element of its URL (assumed: Q2)."""

    AUTHENTICATE = "Authenticate"
    AGENCY_BALANCE = "GetAgencyBalance"
    LOGOUT = "Logout"
    SEARCH = "Search"
    FARE_UPSELL = "FareUpsell"
    FARE_RULE = "FareRule"
    FARE_QUOTE = "FareQuote"
    SSR = "SSR"
    BOOK = "Book"
    TICKET = "Ticket"
    BOOKING_DETAILS = "GetBookingDetails"
    RELEASE_PNR = "ReleasePNRRequest"
    CANCELLATION_CHARGES = "GetCancellationCharges"
    SEND_CHANGE_REQUEST = "SendChangeRequest"
    CHANGE_REQUEST_STATUS = "GetChangeRequestStatus"
    TICKET_REISSUE = "TicketReIssue"  # also the Air Amendment endpoint per the docs (Q5)
    SECTOR_LIST = "GetAirlineSectorList"


METHOD_GROUP: dict[Method, UrlGroup] = {
    Method.AUTHENTICATE: UrlGroup.SHARED,
    Method.AGENCY_BALANCE: UrlGroup.SHARED,
    Method.LOGOUT: UrlGroup.SHARED,
    Method.SEARCH: UrlGroup.SEARCH,
    Method.FARE_UPSELL: UrlGroup.SEARCH,
    Method.FARE_RULE: UrlGroup.AIR,
    # FareQuote and SSR: the PDF doesn't say which host. TBO-OPEN-QUESTION Q2
    Method.FARE_QUOTE: UrlGroup.AIR,
    Method.SSR: UrlGroup.AIR,
    Method.BOOK: UrlGroup.BOOK,
    Method.TICKET: UrlGroup.BOOK,
    Method.BOOKING_DETAILS: UrlGroup.BOOK,
    Method.RELEASE_PNR: UrlGroup.BOOK,
    Method.CANCELLATION_CHARGES: UrlGroup.AIR,
    Method.SEND_CHANGE_REQUEST: UrlGroup.AIR,
    Method.CHANGE_REQUEST_STATUS: UrlGroup.AIR,
    Method.TICKET_REISSUE: UrlGroup.BOOK,
    Method.SECTOR_LIST: UrlGroup.SECTORS,
}

# Book and Ticket get the long timeout (300 s); everything else the default (60 s).
LONG_RUNNING = frozenset({Method.BOOK, Method.TICKET, Method.TICKET_REISSUE})

# Methods that must never be retried after a timeout/network error (the booking may exist).
NEVER_RETRY = frozenset({Method.BOOK, Method.TICKET, Method.TICKET_REISSUE, Method.SEND_CHANGE_REQUEST})

# Keys whose values never reach a log line or the API log table.
SECRET_KEYS = frozenset({"Password", "TokenId"})
PII_KEYS = frozenset(
    {
        # TBO-OPEN-QUESTION Q9 (names): the passenger fields below
        "PassportNo",
        "PAN",
        "DateOfBirth",
        "ContactNo",
        "Email",
        "AddressLine1",
        "PassportIssueDate",
        "PassportExpiry",
    }
)


# --- base -----------------------------------------------------------------------------------


class Wire(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow", use_enum_values=False)

    def to_wire(self) -> dict[str, Any]:
        """The JSON body TBO gets (or, in tests, the body a mock TBO returns)."""
        return _plain(self.model_dump(by_alias=True, exclude_none=True, mode="python"))


def _plain(v: Any) -> Any:
    """Enums → their int/str value, dates → ISO strings; Decimals stay (the client encodes them)."""
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_plain(x) for x in v]
    if isinstance(v, enum.Enum):
        return v.value
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%dT00:00:00")  # TBO date format assumed. TBO-OPEN-QUESTION Q9
    return v


class Error(Wire):
    error_code: int = Field(0, alias="ErrorCode")
    error_message: str = Field("", alias="ErrorMessage")  # TBO-OPEN-QUESTION Q9


def _inner(payload: dict[str, Any]) -> dict[str, Any]:
    """Most TBO responses wrap their body as {"Response": {...}}. TBO-OPEN-QUESTION Q9"""
    inner = payload.get("Response")
    return inner if isinstance(inner, dict) else payload


def error_of(payload: dict[str, Any]) -> Error:
    """The Error object of any response, wrapped or flat. TBO-OPEN-QUESTION Q9 (the nesting)"""
    for body in (_inner(payload), payload):
        err = body.get("Error")
        if isinstance(err, dict):
            return Error.model_validate(err)
    return Error()


def envelope(body: dict[str, Any], *, end_user_ip: str, token_id: str | None) -> dict[str, Any]:
    """Every call carries EndUserIp; every call but Authenticate carries TokenId."""
    out = {**body, "EndUserIp": end_user_ip}
    if token_id is not None:
        out["TokenId"] = token_id
    return out


# --- authentication & balance ---------------------------------------------------------------


class AuthenticateRequest(Wire):
    # The FAQ's Authenticate list is copied from Logout (Q6); these are assumed.
    client_id: str = Field(alias="ClientId")
    user_name: str = Field(alias="UserName")  # TBO-OPEN-QUESTION Q6
    password: str = Field(alias="Password")  # TBO-OPEN-QUESTION Q6
    end_user_ip: str = Field(alias="EndUserIp")


class Member(Wire):
    agency_id: int | None = Field(None, alias="AgencyId")  # TBO-OPEN-QUESTION Q9
    member_id: int | None = Field(None, alias="MemberId")  # TBO-OPEN-QUESTION Q9


class AuthenticateResponse(Wire):
    status: int | None = Field(None, alias="Status")  # TBO-OPEN-QUESTION Q9
    token_id: str | None = Field(None, alias="TokenId")
    error: Error = Field(default_factory=Error, alias="Error")  # TBO-OPEN-QUESTION Q9
    member: Member = Field(default_factory=Member, alias="Member")  # TBO-OPEN-QUESTION Q9


class AgencyBalanceRequest(Wire):  # TBO-OPEN-QUESTION Q9 (all but ClientId/TokenId/EndUserIp)
    client_id: str = Field(alias="ClientId")
    token_agency_id: int | None = Field(None, alias="TokenAgencyId")  # TBO-OPEN-QUESTION Q9
    token_member_id: int | None = Field(None, alias="TokenMemberId")  # TBO-OPEN-QUESTION Q9


class AgencyBalanceResponse(Wire):
    status: int | None = Field(None, alias="Status")  # TBO-OPEN-QUESTION Q9
    cash_balance: Decimal | None = Field(None, alias="CashBalance")  # TBO-OPEN-QUESTION Q9
    credit_balance: Decimal | None = Field(None, alias="CreditBalance")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    def available(self) -> Decimal:
        """What Ticket can deduct from: cash plus credit limit. TBO-OPEN-QUESTION Q11"""
        return (self.cash_balance or Decimal(0)) + (self.credit_balance or Decimal(0))


# --- search ---------------------------------------------------------------------------------


class SearchSegment(Wire):
    origin: str = Field(alias="Origin")  # TBO-OPEN-QUESTION Q9
    destination: str = Field(alias="Destination")  # TBO-OPEN-QUESTION Q9
    cabin: CabinClass = Field(CabinClass.ECONOMY, alias="FlightCabinClass")
    # "2026-12-20T08:00:00": the date plus a TimeSlot.
    preferred_departure_time: str = Field(alias="PreferredDepartureTime")
    preferred_arrival_time: str | None = Field(None, alias="PreferredArrivalTime")  # TBO-OPEN-QUESTION Q9


class SearchRequest(Wire):
    adult_count: int = Field(1, alias="AdultCount")  # TBO-OPEN-QUESTION Q9
    child_count: int = Field(0, alias="ChildCount")  # TBO-OPEN-QUESTION Q9
    infant_count: int = Field(0, alias="InfantCount")  # TBO-OPEN-QUESTION Q9
    direct_flight: bool = Field(False, alias="DirectFlight")
    one_stop_flight: bool = Field(False, alias="OneStopFlight")
    journey_type: JourneyType = Field(alias="JourneyType")
    preferred_airlines: list[str] | None = Field(None, alias="PreferredAirlines")
    segments: list[SearchSegment] = Field(alias="Segments")
    sources: list[str] | None = Field(None, alias="Sources")
    auto_ticketing_only: bool | None = Field(None, alias="AutoTicketingOnly")
    result_fare_type: ResultFareType | None = Field(None, alias="ResultFareType")
    corporate_codes: list[str] | None = Field(None, alias="CorporateCodes")  # element shape: Q9
    # Reissue search (SearchType=1 + PNR + BookingId).
    search_type: int | None = Field(None, alias="SearchType")
    pnr: str | None = Field(None, alias="PNR")
    booking_id: int | None = Field(None, alias="BookingId")


class Airport(Wire):
    code: str = Field(alias="AirportCode")  # TBO-OPEN-QUESTION Q9
    name: str | None = Field(None, alias="AirportName")  # TBO-OPEN-QUESTION Q9
    city_code: str | None = Field(None, alias="CityCode")  # TBO-OPEN-QUESTION Q9
    city_name: str | None = Field(None, alias="CityName")  # TBO-OPEN-QUESTION Q9
    country_code: str | None = Field(None, alias="CountryCode")  # TBO-OPEN-QUESTION Q9


class SegmentOrigin(Wire):
    airport: Airport = Field(alias="Airport")  # TBO-OPEN-QUESTION Q9
    dep_time: str | None = Field(None, alias="DepTime")  # local time, no offset. TBO-OPEN-QUESTION Q9


class SegmentDestination(Wire):
    airport: Airport = Field(alias="Airport")  # TBO-OPEN-QUESTION Q9
    arr_time: str | None = Field(None, alias="ArrTime")  # local time, no offset. TBO-OPEN-QUESTION Q9


class Airline(Wire):
    code: str = Field(alias="AirlineCode")  # TBO-OPEN-QUESTION Q9
    name: str | None = Field(None, alias="AirlineName")  # TBO-OPEN-QUESTION Q9
    flight_number: str = Field(alias="FlightNumber")  # TBO-OPEN-QUESTION Q9
    fare_class: str | None = Field(None, alias="FareClass")  # TBO-OPEN-QUESTION Q9
    operating_carrier: str | None = Field(None, alias="OperatingCarrier")  # TBO-OPEN-QUESTION Q9


class FlightSegment(Wire):
    airline: Airline = Field(alias="Airline")  # TBO-OPEN-QUESTION Q9
    origin: SegmentOrigin = Field(alias="Origin")  # TBO-OPEN-QUESTION Q9
    destination: SegmentDestination = Field(alias="Destination")  # TBO-OPEN-QUESTION Q9
    duration_min: int | None = Field(None, alias="Duration")  # TBO-OPEN-QUESTION Q9
    baggage: str | None = Field(None, alias="Baggage")  # TBO-OPEN-QUESTION Q9
    cabin_baggage: str | None = Field(None, alias="CabinBaggage")  # TBO-OPEN-QUESTION Q9
    # 1 = outbound, 2 = inbound on an international return. TBO-OPEN-QUESTION Q9
    trip_indicator: int | None = Field(None, alias="TripIndicator")


class Fare(Wire):
    currency: str = Field("INR", alias="Currency")  # TBO-OPEN-QUESTION Q9
    base_fare: Decimal = Field(Decimal(0), alias="BaseFare")
    tax: Decimal = Field(Decimal(0), alias="Tax")
    yq_tax: Decimal = Field(Decimal(0), alias="YQTax")  # TBO-OPEN-QUESTION Q9
    additional_txn_fee_ofrd: Decimal = Field(Decimal(0), alias="AdditionalTxnFeeOfrd")  # TBO-OPEN-QUESTION Q9
    additional_txn_fee_pub: Decimal = Field(Decimal(0), alias="AdditionalTxnFeePub")  # TBO-OPEN-QUESTION Q9
    other_charges: Decimal = Field(Decimal(0), alias="OtherCharges")  # TBO-OPEN-QUESTION Q9
    discount: Decimal = Field(Decimal(0), alias="Discount")
    published_fare: Decimal = Field(Decimal(0), alias="PublishedFare")
    offered_fare: Decimal = Field(Decimal(0), alias="OfferedFare")
    commission_earned: Decimal = Field(Decimal(0), alias="CommissionEarned")  # TBO-OPEN-QUESTION Q9
    plb_earned: Decimal = Field(Decimal(0), alias="PLBEarned")  # TBO-OPEN-QUESTION Q9
    incentive_earned: Decimal = Field(Decimal(0), alias="IncentiveEarned")  # TBO-OPEN-QUESTION Q9
    tds_on_commission: Decimal = Field(Decimal(0), alias="TdsOnCommission")  # TBO-OPEN-QUESTION Q9
    tds_on_plb: Decimal = Field(Decimal(0), alias="TdsOnPLB")  # TBO-OPEN-QUESTION Q9
    tds_on_incentive: Decimal = Field(Decimal(0), alias="TdsOnIncentive")  # TBO-OPEN-QUESTION Q9
    # GST on TBO's service. The field name is unknown. TBO-OPEN-QUESTION Q9
    gst: Decimal = Field(Decimal(0), alias="GST")


class FareBreakdown(Wire):
    currency: str = Field("INR", alias="Currency")  # TBO-OPEN-QUESTION Q9
    passenger_type: PaxType = Field(alias="PassengerType")  # TBO-OPEN-QUESTION Q9
    passenger_count: int = Field(alias="PassengerCount")
    base_fare: Decimal = Field(Decimal(0), alias="BaseFare")
    tax: Decimal = Field(Decimal(0), alias="Tax")
    yq_tax: Decimal = Field(Decimal(0), alias="YQTax")  # TBO-OPEN-QUESTION Q9
    additional_txn_fee_ofrd: Decimal = Field(Decimal(0), alias="AdditionalTxnFeeOfrd")  # TBO-OPEN-QUESTION Q9
    additional_txn_fee_pub: Decimal = Field(Decimal(0), alias="AdditionalTxnFeePub")  # TBO-OPEN-QUESTION Q9


class MiniFareRule(Wire):
    journey_points: str | None = Field(None, alias="JourneyPoints")  # TBO-OPEN-QUESTION Q9
    type: MiniFareRuleType = Field(alias="Type")
    from_: str | None = Field(None, alias="From")  # time window start. TBO-OPEN-QUESTION Q9
    to: str | None = Field(None, alias="To")  # TBO-OPEN-QUESTION Q9
    unit: str | None = Field(None, alias="Unit")  # e.g. "HOURS". TBO-OPEN-QUESTION Q9
    details: str | None = Field(None, alias="Details")  # the fee, as text. TBO-OPEN-QUESTION Q9
    pax_type: PaxType | None = Field(None, alias="PaxType")  # "fee per passenger type": Q9
    online_refund_allowed: bool | None = Field(None, alias="OnlineRefundAllowed")
    online_reissue_allowed: bool | None = Field(None, alias="OnlineReissueAllowed")  # TBO-OPEN-QUESTION Q3


class SearchResult(Wire):
    result_index: str = Field(alias="ResultIndex")  # a string, whatever the docs' "Integer" says
    source: int | str | None = Field(None, alias="Source")  # GDS/NDC/LCC code. TBO-OPEN-QUESTION Q9
    is_lcc: bool = Field(alias="IsLCC")
    is_refundable: bool | None = Field(None, alias="IsRefundable")  # TBO-OPEN-QUESTION Q9
    airline_remark: str | None = Field(None, alias="AirlineRemark")
    fare: Fare = Field(alias="Fare")  # TBO-OPEN-QUESTION Q9
    fare_breakdown: list[FareBreakdown] = Field(default_factory=list, alias="FareBreakdown")
    # One inner list per direction. TBO-OPEN-QUESTION Q9
    segments: list[list[FlightSegment]] = Field(default_factory=list, alias="Segments")
    last_ticket_date: str | None = Field(None, alias="LastTicketDate")
    validating_airline: str | None = Field(None, alias="ValidatingAirline")  # TBO-OPEN-QUESTION Q9
    smart_choice_ranking: int | None = Field(None, alias="SmartChoiceRanking")  # name/type: Q9
    non_stop_first_ranking: int | None = Field(None, alias="NonStopFirstRanking")  # name/type: Q9
    # Gone from V11 Search (fetched with FareRule), kept for FareQuote/older responses.
    mini_fare_rules: list[list[MiniFareRule]] | None = Field(None, alias="MiniFareRules")
    is_ndc: bool | None = Field(None, alias="IsNDC")  # how NDC is flagged: TBO-OPEN-QUESTION Q9


class SearchResponse(Wire):
    trace_id: str | None = Field(None, alias="TraceId")
    # Domestic normal return: [OB results, IB results]; everything else: one list.
    results: list[list[SearchResult]] = Field(default_factory=list, alias="Results")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> SearchResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}  # TBO-OPEN-QUESTION Q9


# --- sector list ------------------------------------------------------------------------------


class SectorListRequest(Wire):
    pass  # beyond TokenId/EndUserIp: unknown. TBO-OPEN-QUESTION Q9


class Sector(Wire):
    airline_code: str = Field(alias="AirlineCode")  # TBO-OPEN-QUESTION Q9
    origin: str = Field(alias="Origin")  # TBO-OPEN-QUESTION Q9
    destination: str = Field(alias="Destination")  # TBO-OPEN-QUESTION Q9


class SectorListResponse(Wire):
    sectors: list[Sector] = Field(default_factory=list, alias="Sectors")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> SectorListResponse:
        return cls.model_validate(_inner(payload))


# --- fare rule / upsell -----------------------------------------------------------------------


class FareRuleRequest(Wire):
    trace_id: str = Field(alias="TraceId")
    result_index: str = Field(alias="ResultIndex")


class FareRuleText(Wire):
    origin: str | None = Field(None, alias="Origin")  # TBO-OPEN-QUESTION Q9
    destination: str | None = Field(None, alias="Destination")  # TBO-OPEN-QUESTION Q9
    airline: str | None = Field(None, alias="Airline")  # TBO-OPEN-QUESTION Q9
    detail: str | None = Field(None, alias="FareRuleDetail")  # TBO-OPEN-QUESTION Q9


class FareRuleResponse(Wire):
    trace_id: str | None = Field(None, alias="TraceId")
    fare_rules: list[FareRuleText] = Field(default_factory=list, alias="FareRules")  # TBO-OPEN-QUESTION Q9
    mini_fare_rules: list[list[MiniFareRule]] = Field(default_factory=list, alias="MiniFareRules")
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> FareRuleResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


FARE_UPSELL_MAX_INDEXES = 10


class FareUpsellRequest(Wire):
    trace_id: str = Field(alias="TraceId")
    result_indexes: list[str] = Field(alias="ResultIndex")  # list form and name: TBO-OPEN-QUESTION Q9


class UpsellOption(Wire):  # the whole shape: TBO-OPEN-QUESTION Q9
    result_index: str = Field(alias="ResultIndex")
    fare_family: str | None = Field(None, alias="FareFamily")  # TBO-OPEN-QUESTION Q9
    baggage: str | None = Field(None, alias="Baggage")  # TBO-OPEN-QUESTION Q9
    cabin_baggage: str | None = Field(None, alias="CabinBaggage")  # TBO-OPEN-QUESTION Q9
    inclusions: list[str] = Field(default_factory=list, alias="FareInclusions")  # TBO-OPEN-QUESTION Q9
    fare: Fare | None = Field(None, alias="Fare")  # TBO-OPEN-QUESTION Q9


class FareUpsellResponse(Wire):
    trace_id: str | None = Field(None, alias="TraceId")
    results: list[UpsellOption] = Field(default_factory=list, alias="Results")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> FareUpsellResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


# --- fare quote -------------------------------------------------------------------------------


class FareQuoteRequest(Wire):
    trace_id: str = Field(alias="TraceId")
    # Special return: "OB,IB" comma-joined (PDF section 4).
    result_index: str = Field(alias="ResultIndex")


class FareQuoteResult(SearchResult):
    """FareQuote's result: the search result plus the flags that shape Book/Ticket (all named in
    the PDF; where they sit in the response is assumed to be on the result: Q9)."""

    is_gst_mandatory: bool = Field(False, alias="IsGSTMandatory")
    gst_allowed: bool = Field(False, alias="GSTAllowed")
    is_passport_required_at_book: bool = Field(False, alias="IsPassportRequiredAtBook")
    is_passport_required_at_ticket: bool = Field(False, alias="IsPassportRequiredAtTicket")
    is_passport_full_detail_required_at_book: bool = Field(False, alias="IsPassportFullDetailRequiredAtBook")
    is_pan_required_at_book: bool = Field(False, alias="IsPanRequiredAtBook")
    is_pan_required_at_ticket: bool = Field(False, alias="IsPanRequiredAtTicket")
    is_hold_allowed: bool = Field(False, alias="IsHoldAllowed")
    is_hold_allowed_with_ssr: bool = Field(False, alias="IsHoldAllowedWithSSR")
    is_hold_mandatory_with_ssr: bool = Field(False, alias="IsHoldMandatoryWithSSR")
    is_seat_mandatory: bool = Field(False, alias="isseatmandatory")
    is_meal_mandatory: bool = Field(False, alias="ismealmandatory")
    is_bookable_if_seat_not_available: bool = Field(False, alias="IsBookableIfSeatNotAvailable")
    # Values are unknown (e.g. what to put in an empty first name). TBO-OPEN-QUESTION Q9
    first_name_format: str | None = Field(None, alias="FirstNameFormat")
    last_name_format: str | None = Field(None, alias="LastNameFormat")
    flight_detail_change_info: str | None = Field(None, alias="FlightDetailChangeInfo")  # type: Q9


class FareQuoteResponse(Wire):
    trace_id: str | None = Field(None, alias="TraceId")
    is_price_changed: bool = Field(False, alias="IsPriceChanged")
    result: FareQuoteResult | None = Field(None, alias="Results")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> FareQuoteResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


# --- SSR --------------------------------------------------------------------------------------


class SsrRequest(Wire):
    trace_id: str = Field(alias="TraceId")
    result_index: str = Field(alias="ResultIndex")


class SsrOptionWire(Wire):
    """One LCC baggage / meal / seat option (the three share these fields). TBO-OPEN-QUESTION Q9"""

    airline_code: str | None = Field(None, alias="AirlineCode")  # TBO-OPEN-QUESTION Q9
    flight_number: str | None = Field(None, alias="FlightNumber")  # TBO-OPEN-QUESTION Q9
    way_type: int | None = Field(None, alias="WayType")  # TBO-OPEN-QUESTION Q9
    code: str = Field(alias="Code")  # TBO-OPEN-QUESTION Q9
    description: str | int | None = Field(None, alias="Description")  # TBO-OPEN-QUESTION Q9
    weight: int | None = Field(None, alias="Weight")  # baggage. TBO-OPEN-QUESTION Q9
    seat_no: str | None = Field(None, alias="SeatNo")  # seats. TBO-OPEN-QUESTION Q9
    row_no: str | None = Field(None, alias="RowNo")  # seats. TBO-OPEN-QUESTION Q9
    availability_type: int | None = Field(None, alias="AvailablityType")  # sic. TBO-OPEN-QUESTION Q9
    quantity: int | None = Field(None, alias="Quantity")  # meals. TBO-OPEN-QUESTION Q9
    currency: str = Field("INR", alias="Currency")  # TBO-OPEN-QUESTION Q9
    price: Decimal = Field(Decimal(0), alias="Price")
    origin: str | None = Field(None, alias="Origin")  # TBO-OPEN-QUESTION Q9
    destination: str | None = Field(None, alias="Destination")  # TBO-OPEN-QUESTION Q9


class SeatRow(Wire):
    seats: list[SsrOptionWire] = Field(default_factory=list, alias="Seats")  # TBO-OPEN-QUESTION Q9


class SegmentSeat(Wire):
    rows: list[SeatRow] = Field(default_factory=list, alias="RowSeats")  # TBO-OPEN-QUESTION Q9


class SeatDynamicBlock(Wire):
    segment_seats: list[SegmentSeat] = Field(
        default_factory=list, alias="SegmentSeat"
    )  # TBO-OPEN-QUESTION Q9


class NonLccPreference(Wire):  # non-LCC Meal / Seat: request only, no price
    code: str = Field(alias="Code")  # TBO-OPEN-QUESTION Q9
    description: str | None = Field(None, alias="Description")  # TBO-OPEN-QUESTION Q9


class SsrResponse(Wire):
    trace_id: str | None = Field(None, alias="TraceId")
    # LCC: one inner list per journey/segment. TBO-OPEN-QUESTION Q9 (nesting)
    baggage: list[list[SsrOptionWire]] = Field(default_factory=list, alias="Baggage")
    meal_dynamic: list[list[SsrOptionWire]] = Field(default_factory=list, alias="MealDynamic")
    seat_dynamic: list[SeatDynamicBlock] = Field(default_factory=list, alias="SeatDynamic")
    # Non-LCC.
    meal: list[NonLccPreference] = Field(default_factory=list, alias="Meal")
    seat_preference: list[NonLccPreference] = Field(
        default_factory=list, alias="SeatPreference"
    )  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> SsrResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


# --- passengers, Book, Ticket -----------------------------------------------------------------


class PaxFare(Wire):
    """Per-passenger fare in Book/Ticket = FareQuote FareBreakdown ÷ PassengerCount."""

    base_fare: Decimal = Field(alias="BaseFare")
    tax: Decimal = Field(alias="Tax")
    yq_tax: Decimal = Field(Decimal(0), alias="YQTax")  # TBO-OPEN-QUESTION Q9
    additional_txn_fee_pub: Decimal = Field(Decimal(0), alias="AdditionalTxnFeePub")  # TBO-OPEN-QUESTION Q9
    additional_txn_fee_ofrd: Decimal = Field(Decimal(0), alias="AdditionalTxnFeeOfrd")  # TBO-OPEN-QUESTION Q9


class GuardianDetails(Wire):
    title: str = Field(alias="Title")  # TBO-OPEN-QUESTION Q9
    first_name: str = Field(alias="FirstName")  # TBO-OPEN-QUESTION Q9
    last_name: str = Field(alias="LastName")  # TBO-OPEN-QUESTION Q9
    pan: str | None = Field(None, alias="PAN")  # TBO-OPEN-QUESTION Q9
    passport_no: str | None = Field(None, alias="PassportNo")  # TBO-OPEN-QUESTION Q9


class PassengerWire(Wire):
    title: str = Field(alias="Title")
    first_name: str = Field(alias="FirstName")  # TBO-OPEN-QUESTION Q9
    last_name: str = Field(alias="LastName")  # TBO-OPEN-QUESTION Q9
    pax_type: PaxType = Field(alias="PaxType")
    date_of_birth: datetime | None = Field(None, alias="DateOfBirth")  # TBO-OPEN-QUESTION Q9
    gender: Gender = Field(alias="Gender")
    passport_no: str | None = Field(None, alias="PassportNo")  # TBO-OPEN-QUESTION Q9
    passport_expiry: datetime | None = Field(None, alias="PassportExpiry")  # TBO-OPEN-QUESTION Q9
    passport_issue_date: datetime | None = Field(None, alias="PassportIssueDate")  # TBO-OPEN-QUESTION Q9
    passport_issue_country: str | None = Field(None, alias="PassportIssueCountryCode")  # TBO-OPEN-QUESTION Q9
    pan: str | None = Field(None, alias="PAN")  # TBO-OPEN-QUESTION Q9
    address_line1: str | None = Field(None, alias="AddressLine1")  # TBO-OPEN-QUESTION Q9
    city: str | None = Field(None, alias="City")  # TBO-OPEN-QUESTION Q9
    country_code: str | None = Field(None, alias="CountryCode")  # TBO-OPEN-QUESTION Q9
    nationality: str | None = Field(None, alias="Nationality")  # TBO-OPEN-QUESTION Q9
    contact_no: str | None = Field(None, alias="ContactNo")  # TBO-OPEN-QUESTION Q9
    cell_country_code: str | None = Field(None, alias="CellCountryCode")
    email: str | None = Field(None, alias="Email")  # TBO-OPEN-QUESTION Q9
    is_lead_pax: bool = Field(False, alias="IsLeadPax")  # TBO-OPEN-QUESTION Q9
    fare: PaxFare = Field(alias="Fare")  # TBO-OPEN-QUESTION Q9
    gst_company_name: str | None = Field(None, alias="GSTCompanyName")  # TBO-OPEN-QUESTION Q9
    gst_number: str | None = Field(None, alias="GSTNumber")  # TBO-OPEN-QUESTION Q9
    gst_company_email: str | None = Field(None, alias="GSTCompanyEmail")  # TBO-OPEN-QUESTION Q9
    gst_company_contact_number: str | None = Field(
        None, alias="GSTCompanyContactNumber"
    )  # TBO-OPEN-QUESTION Q9
    gst_company_address: str | None = Field(None, alias="GSTCompanyAddress")  # TBO-OPEN-QUESTION Q9
    guardian_details: GuardianDetails | None = Field(None, alias="GuardianDetails")
    # LCC: arrays, sent in Ticket (or Book when held), never null.
    baggage: list[SsrOptionWire] | None = Field(None, alias="Baggage")
    meal_dynamic: list[SsrOptionWire] | None = Field(None, alias="MealDynamic")
    seat_dynamic: list[SsrOptionWire] | None = Field(None, alias="SeatDynamic")
    # Non-LCC: single objects, sent in Book.
    meal: NonLccPreference | None = Field(None, alias="Meal")
    seat: NonLccPreference | None = Field(None, alias="Seat")


class BookRequest(Wire):
    trace_id: str = Field(alias="TraceId")
    result_index: str = Field(alias="ResultIndex")
    passengers: list[PassengerWire] = Field(alias="Passengers")  # TBO-OPEN-QUESTION Q9
    agent_reference_no: str | None = Field(None, alias="AgentReferenceNo")  # TBO-OPEN-QUESTION Q9
    is_allow_booking_without_seat: bool | None = Field(None, alias="IsAllowBookingWithoutSeat")


class TicketPassport(Wire):  # non-LCC Ticket when IsPassportRequiredAtTicket. Whole shape: Q9
    pax_id: int = Field(alias="PaxId")  # TBO-OPEN-QUESTION Q9
    passport_no: str = Field(alias="PassportNo")  # TBO-OPEN-QUESTION Q9
    passport_expiry: datetime = Field(alias="PassportExpiry")  # TBO-OPEN-QUESTION Q9
    date_of_birth: datetime | None = Field(None, alias="DateOfBirth")  # TBO-OPEN-QUESTION Q9


class TicketRequest(Wire):
    trace_id: str = Field(alias="TraceId")
    # LCC (direct ticket): ResultIndex + Passengers.
    result_index: str | None = Field(None, alias="ResultIndex")
    passengers: list[PassengerWire] | None = Field(None, alias="Passengers")  # TBO-OPEN-QUESTION Q9
    # Non-LCC, or an LCC that was held first: PNR + BookingId.
    pnr: str | None = Field(None, alias="PNR")
    booking_id: int | None = Field(None, alias="BookingId")
    passport: list[TicketPassport] | None = Field(None, alias="Passport")  # TBO-OPEN-QUESTION Q9
    is_price_change_accepted: bool | None = Field(None, alias="IsPriceChangeAccepted")
    agent_reference_no: str | None = Field(None, alias="AgentReferenceNo")  # TBO-OPEN-QUESTION Q9
    is_allow_booking_without_seat: bool | None = Field(None, alias="IsAllowBookingWithoutSeat")


class Ticket(Wire):
    ticket_id: int | None = Field(None, alias="TicketId")  # TBO-OPEN-QUESTION Q9
    ticket_number: str | None = Field(None, alias="TicketNumber")  # TBO-OPEN-QUESTION Q9
    status: str | None = Field(None, alias="Status")  # TBO-OPEN-QUESTION Q9


class ItineraryPassenger(Wire):
    pax_id: int | None = Field(None, alias="PaxId")  # TBO-OPEN-QUESTION Q9
    title: str | None = Field(None, alias="Title")
    first_name: str | None = Field(None, alias="FirstName")  # TBO-OPEN-QUESTION Q9
    last_name: str | None = Field(None, alias="LastName")  # TBO-OPEN-QUESTION Q9
    pax_type: PaxType | None = Field(None, alias="PaxType")
    is_lead_pax: bool = Field(False, alias="IsLeadPax")  # TBO-OPEN-QUESTION Q9
    ticket: Ticket | None = Field(None, alias="Ticket")  # TBO-OPEN-QUESTION Q9


class FlightItinerary(Wire):
    booking_id: int | None = Field(None, alias="BookingId")
    pnr: str | None = Field(None, alias="PNR")
    is_lcc: bool | None = Field(None, alias="IsLCC")
    # Booking status code; its values are unknown (BOOKING_STATUS below). TBO-OPEN-QUESTION Q12
    status: int | None = Field(None, alias="Status")
    last_ticket_date: str | None = Field(None, alias="LastTicketDate")
    fare: Fare | None = Field(None, alias="Fare")  # TBO-OPEN-QUESTION Q9
    passengers: list[ItineraryPassenger] = Field(
        default_factory=list, alias="Passenger"
    )  # TBO-OPEN-QUESTION Q9
    segments: list[FlightSegment] = Field(default_factory=list, alias="Segments")  # TBO-OPEN-QUESTION Q9
    airline_code: str | None = Field(None, alias="AirlineCode")  # TBO-OPEN-QUESTION Q9
    invoice_no: str | None = Field(None, alias="InvoiceNo")  # TBO-OPEN-QUESTION Q9
    invoice_amount: Decimal | None = Field(None, alias="InvoiceAmount")  # TBO-OPEN-QUESTION Q9


class BookingOutcome(Wire):
    """The inner result of Book and Ticket."""

    pnr: str | None = Field(None, alias="PNR")
    booking_id: int | None = Field(None, alias="BookingId")
    is_price_changed: bool = Field(False, alias="IsPriceChanged")
    is_time_changed: bool = Field(False, alias="IsTimeChanged")  # TBO-OPEN-QUESTION Q9
    ticket_status: TicketStatus | None = Field(None, alias="TicketStatus")
    ssr_denied: bool | None = Field(None, alias="SSRDenied")  # TBO-OPEN-QUESTION Q9
    ssr_message: str | None = Field(None, alias="SSRMessage")  # TBO-OPEN-QUESTION Q9
    itinerary: FlightItinerary | None = Field(None, alias="FlightItinerary")  # TBO-OPEN-QUESTION Q9


class BookingCallResponse(Wire):
    """Book and Ticket responses: {"Response": {TraceId, Error, "Response": {...}}}. The double
    nesting is assumed. TBO-OPEN-QUESTION Q9"""

    trace_id: str | None = Field(None, alias="TraceId")
    error: Error = Field(default_factory=Error, alias="Error")
    outcome: BookingOutcome = Field(default_factory=BookingOutcome, alias="Response")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> BookingCallResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


class BookingDetailsRequest(Wire):
    # Any one of: BookingId; TraceId; PNR + lead pax first/last name (PDF section 8).
    booking_id: int | None = Field(None, alias="BookingId")
    trace_id: str | None = Field(None, alias="TraceId")
    pnr: str | None = Field(None, alias="PNR")
    first_name: str | None = Field(None, alias="FirstName")  # TBO-OPEN-QUESTION Q9
    last_name: str | None = Field(None, alias="LastName")  # TBO-OPEN-QUESTION Q9


class BookingDetailsResponse(Wire):
    trace_id: str | None = Field(None, alias="TraceId")
    itinerary: FlightItinerary | None = Field(None, alias="FlightItinerary")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> BookingDetailsResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


# FlightItinerary.Status → our reading. Unknown until the docs arrive (Q12), so empty: the
# reconciler falls back to PNR / ticket numbers and the "under process" message.
BOOKING_STATUS: dict[int, str] = {}  # e.g. {1: "ticketed", 5: "in_process"}. TBO-OPEN-QUESTION Q12

# How GetBookingDetails says "booking under process": the message text (the docs quote it).
UNDER_PROCESS_TEXT = "under process"  # TBO-OPEN-QUESTION Q12


# --- after booking ----------------------------------------------------------------------------


class ReleasePnrRequest(Wire):
    booking_id: int = Field(alias="BookingId")
    source: int | str | None = Field(None, alias="Source")  # TBO-OPEN-QUESTION Q9


class SimpleResponse(Wire):
    """ReleasePNRRequest, Logout and other calls whose body we only check for an Error."""

    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> SimpleResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


class CancellationChargesRequest(Wire):
    booking_id: int = Field(alias="BookingId")
    request_type: ChangeRequestType = Field(
        ChangeRequestType.FULL_CANCELLATION, alias="RequestType"
    )  # TBO-OPEN-QUESTION Q9
    booking_mode: int = Field(5, alias="BookingMode")  # 5 = API. TBO-OPEN-QUESTION Q9


class CancellationChargesResponse(Wire):
    refund_amount: Decimal | None = Field(None, alias="RefundAmount")  # TBO-OPEN-QUESTION Q9
    cancellation_charge: Decimal | None = Field(None, alias="CancellationCharge")  # TBO-OPEN-QUESTION Q9
    remarks: str | None = Field(None, alias="Remarks")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> CancellationChargesResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


class ChangeSector(Wire):
    origin: str = Field(alias="Origin")  # TBO-OPEN-QUESTION Q9
    destination: str = Field(alias="Destination")  # TBO-OPEN-QUESTION Q9


class SendChangeRequestRequest(Wire):
    booking_id: int = Field(alias="BookingId")
    request_type: ChangeRequestType = Field(alias="RequestType")  # TBO-OPEN-QUESTION Q9
    cancellation_type: CancellationType = Field(
        CancellationType.OTHERS, alias="CancellationType"
    )  # TBO-OPEN-QUESTION Q9
    sectors: list[ChangeSector] | None = Field(None, alias="Sectors")  # partial only. TBO-OPEN-QUESTION Q9
    ticket_ids: list[int] | None = Field(None, alias="TicketId")  # partial only. TBO-OPEN-QUESTION Q9
    remarks: str = Field("", alias="Remarks")  # TBO-OPEN-QUESTION Q9


class ChangeRequestInfo(Wire):
    change_request_id: int = Field(alias="ChangeRequestId")  # TBO-OPEN-QUESTION Q9
    ticket_id: int | None = Field(None, alias="TicketId")  # TBO-OPEN-QUESTION Q9
    status: int | None = Field(None, alias="ChangeRequestStatus")  # TBO-OPEN-QUESTION Q9


class SendChangeRequestResponse(Wire):
    infos: list[ChangeRequestInfo] = Field(default_factory=list, alias="TicketCRInfo")  # TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> SendChangeRequestResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


class ChangeRequestStatusRequest(Wire):
    change_request_id: int = Field(alias="ChangeRequestId")  # TBO-OPEN-QUESTION Q9


class ChangeRequestStatusResponse(Wire):
    change_request_id: int | None = Field(None, alias="ChangeRequestId")  # TBO-OPEN-QUESTION Q9
    refunded_amount: Decimal | None = Field(None, alias="RefundedAmount")  # TBO-OPEN-QUESTION Q9
    cancellation_charge: Decimal | None = Field(None, alias="CancellationCharge")  # TBO-OPEN-QUESTION Q9
    service_tax_on_raf: Decimal | None = Field(None, alias="ServiceTaxOnRAF")  # TBO-OPEN-QUESTION Q9
    status: int | None = Field(None, alias="ChangeRequestStatus")  # values unknown. TBO-OPEN-QUESTION Q9
    error: Error = Field(default_factory=Error, alias="Error")

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> ChangeRequestStatusResponse:
        return cls.model_validate(_inner(payload))

    def wrap(self) -> dict[str, Any]:
        return {"Response": self.to_wire()}


# ChangeRequestStatus values that mean "settled" (refund known). TBO-OPEN-QUESTION Q9
CHANGE_REQUEST_DONE: frozenset[int] = frozenset({4})


class TicketReissueRequest(Wire):  # the whole shape is unknown. TBO-OPEN-QUESTION Q9
    trace_id: str = Field(alias="TraceId")
    result_index: str = Field(alias="ResultIndex")
    booking_id: int = Field(alias="BookingId")
    pnr: str = Field(alias="PNR")
    is_price_change_accepted: bool | None = Field(None, alias="IsPriceChangeAccepted")
