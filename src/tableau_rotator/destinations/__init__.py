"""Destinations receive a rotated credential. Only Tableau is implemented."""

from tableau_rotator.destinations.base import (
    DeliveryResult,
    Destination,
    Target,
    VerificationResult,
)

__all__ = ["DeliveryResult", "Destination", "Target", "VerificationResult"]
