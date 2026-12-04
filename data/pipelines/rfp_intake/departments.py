"""TrackFlow departments and business constants from the Milestone 9 BRIEFING."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Department:
    department_id: str
    name: str
    owner: str
    service: str
    contributes: tuple[str, ...]


DEPARTMENTS: dict[str, Department] = {
    "warehouse": Department(
        "warehouse",
        "Warehouse Operations",
        "Ana Whitfield",
        "warehousing",
        ("Storage capacity", "Cost per pallet/SKU", "Onboarding time"),
    ),
    "lastmile": Department(
        "lastmile",
        "Last Mile and Carrier Management",
        "Carlos Vega",
        "last_mile",
        ("Cost per shipment", "Available carriers by destination", "Delivery SLA"),
    ),
    "reverse": Department(
        "reverse",
        "Reverse Logistics",
        "Sofía Ramos",
        "reverse_logistics",
        ("Returns processing cost", "Returns turnaround time"),
    ),
}

SERVICE_TO_DEPARTMENT = {department.service: department.department_id for department in DEPARTMENTS.values()}

# Owner of RFPs; receives anything no department owns and any worker conflicts.
COMMERCIAL_DIRECTOR = {"name": "Miguel Torres", "role": "Commercial Director"}

COUNTRY_CURRENCY = {"US": "USD", "ES": "EUR"}
COUNTRY_NAMES = {"US": "United States", "ES": "Spain"}
# TrackFlow sites: Los Angeles (US) and Zaragoza (Spain).
COUNTRY_WAREHOUSE = {"US": "Los Angeles (LA)", "ES": "Zaragoza (ZGZ)"}

MIN_RETURNS_TURNAROUND_HOURS = 48
