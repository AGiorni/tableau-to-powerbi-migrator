"""Validation of generated DAX and of the written project.

The written project is checked by two required tools: the TMDL validator (Microsoft's TOM) and
``powerbi-report-author`` (PBIR). ``missing_validators`` says which of them isn't installed.
"""

from t2pbi.validate.dax import DaxIssue, validate_dax
from t2pbi.validate.pbir_cli import pbir_validator_available
from t2pbi.validate.tmdl_cli import tmdl_validator_available


def missing_validators() -> list[str]:
    """The required validators that aren't installed, each with how to install it."""

    missing = []
    if not tmdl_validator_available():
        missing.append(
            "the TMDL validator: dotnet publish tools/tmdl-validate -c Release -o "
            "tools/tmdl-validate/bin/publish (needs the .NET 8 SDK)"
        )
    if not pbir_validator_available():
        missing.append("the PBIR validator (powerbi-report-author): npm ci in tools/ (needs Node.js)")
    return missing


__all__ = ["DaxIssue", "missing_validators", "validate_dax"]
