from flightwall.data import airports
from flightwall.models import Airline, Airport, Route


def test_lookup_iata_icao_case_and_unknown():
    zrh = airports.lookup("ZRH")
    assert zrh is airports.lookup("lszh")
    assert zrh.city == "Zurich" and zrh.country == "CH" and abs(zrh.lat - 47.458) < 0.01
    assert airports.lookup("JFK").icao == "KJFK"
    assert airports.lookup("XQXQ") is None and airports.lookup("") is None and airports.lookup(None) is None


def test_airlines():
    assert airports.airline("swr").name == "Swiss International Air Lines"
    assert airports.airline_from_callsign("EZY87PF").iata == "U2"
    assert airports.airline_from_callsign("HBVIA") is None      # registration-style callsign
    assert airports.airline_from_callsign(None) is None


def test_complete_route_fills_missing_fields():
    r = Route(callsign="ABC123", airline=Airline(icao="DLH"),
              origin=Airport(icao="LSZH"), destination=Airport(icao="", iata="LHR", city="Londres"))
    c = airports.complete_route(r)
    assert c.airline.name == "Lufthansa" and c.airline.iata == "LH"
    assert c.origin.iata == "ZRH" and c.origin.city == "Zurich" and c.origin.lat is not None
    assert c.destination.icao == "EGLL" and c.destination.city == "Londres"  # existing value kept
    assert airports.complete_route(None) is None


def test_bundled_files_are_compact():
    assert airports.AIRPORTS_CSV.stat().st_size < 1_000_000
    assert airports.AIRLINES_CSV.stat().st_size < 200_000
