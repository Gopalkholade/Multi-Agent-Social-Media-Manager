"""FinOps USD spend tracking and budget circuit breakers."""
from __future__ import annotations

from dataclasses import dataclass, field

from src.core.config import BillingSource, get_settings


class BudgetExceededError(RuntimeError):
    """Raised when a campaign or tenant exceeds its USD budget ceiling."""


@dataclass
class FinOpsTracker:
    """Tracks per-campaign and per-agent USD spend and enforces budget caps."""

    tenant_monthly_budget_usd: float
    tenant_current_month_spend_usd: float
    campaign_budget_limit_usd: float
    billing_source: BillingSource = BillingSource.PLATFORM
    campaign_usd_spent: float = 0.0
    agent_spend_breakdown: dict[str, float] = field(default_factory=dict)

    @classmethod
    def for_campaign(
        cls,
        *,
        tenant_monthly_budget_usd: float,
        tenant_current_month_spend_usd: float,
        quality_boost: bool = False,
        has_byok: bool = False,
        campaign_budget_limit_usd: float | None = None,
    ) -> FinOpsTracker:
        settings = get_settings()
        if campaign_budget_limit_usd is None:
            campaign_budget_limit_usd = (
                settings.quality_boost_budget_cap_usd
                if quality_boost
                else settings.default_campaign_budget_usd
            )
        billing_source = BillingSource.TENANT_BYOK if has_byok else BillingSource.PLATFORM
        return cls(
            tenant_monthly_budget_usd=float(tenant_monthly_budget_usd),
            tenant_current_month_spend_usd=float(tenant_current_month_spend_usd),
            campaign_budget_limit_usd=float(campaign_budget_limit_usd),
            billing_source=billing_source,
        )

    def ensure_within_budget(self) -> None:
        """Raise BudgetExceededError if campaign or platform monthly cap is exhausted."""
        if self.campaign_usd_spent >= self.campaign_budget_limit_usd:
            raise BudgetExceededError(
                f"Campaign budget limit reached: ${self.campaign_usd_spent:.4f} >= "
                f"${self.campaign_budget_limit_usd:.4f}"
            )
        if self.billing_source == BillingSource.PLATFORM:
            projected_monthly = self.tenant_current_month_spend_usd + self.campaign_usd_spent
            if projected_monthly >= self.tenant_monthly_budget_usd:
                raise BudgetExceededError(
                    f"Tenant monthly platform budget reached: ${projected_monthly:.4f} >= "
                    f"${self.tenant_monthly_budget_usd:.4f}"
                )

    def record_spend(self, agent_name: str, usd_amount: float) -> float:
        """Record USD spend for an agent and verify circuit breakers."""
        cost = max(0.0, float(usd_amount))
        self.campaign_usd_spent = round(self.campaign_usd_spent + cost, 6)
        prev = self.agent_spend_breakdown.get(agent_name, 0.0)
        self.agent_spend_breakdown[agent_name] = round(prev + cost, 6)
        self.ensure_within_budget()
        return self.campaign_usd_spent
