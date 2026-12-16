from typing import Literal
from pydantic import BaseModel, Field
from app.schemas.process import ProcessConfig
from app.schemas.resource import ResourceProfile


class PipelinePricingStage(BaseModel):
    name: str
    category: str
    avg_time_minutes: float = Field(gt=0)
    bot_avg_time_minutes: float = Field(gt=0, default=4.0)
    mode: Literal["human", "bot", "mix"] = "human"
    human_role: Literal["auxiliar", "tecnico"] = "auxiliar"
    pass_through_rate: float = Field(gt=0, le=1.0, default=1.0)
    share_bot_pool: bool = False


class PricingSimulationRequest(BaseModel):
    process: ProcessConfig
    human_profile: ResourceProfile
    bot_profile: ResourceProfile
    pipeline_stages: list[PipelinePricingStage] | None = None
    tecnico_monthly_cost: float = Field(ge=0, default=3_800_000.0)
    target_margin_pct: float = Field(ge=0.05, le=0.80, default=0.30)
    avg_invoice_value: float = Field(gt=0, default=350_000.0, description="Valor promedio facturado por cuenta ($)")
    success_fee_pct: float = Field(ge=0.002, le=0.25, default=0.025, description="% sobre valor facturado/recuperado")
    profitability_weight: float = Field(
        ge=0.0,
        le=1.0,
        default=0.50,
        description="Peso de la rentabilidad frente a la aceptación de mercado (0 a 1)",
    )
    min_acceptance_threshold: int = Field(
        ge=0,
        le=100,
        default=75,
        description="Umbral mínimo de aceptación; modelos por debajo reciben penalización comercial",
    )
    volume_tiers: list[int] | None = Field(
        default=None,
        description="Lista opcional de volúmenes mensuales a evaluar",
    )


class VolumeTierResult(BaseModel):
    tier_label: str
    min_volume: int
    max_volume: int
    optimal_humans: int
    optimal_bots: int
    solo_humans_needed: int
    monthly_operational_cost: float
    unit_cost_per_invoice: float
    recommended_unit_price: float
    recommended_monthly_price: float
    resource_jump_note: str


class MonetizationOption(BaseModel):
    model_id: str
    model_name: str
    estimated_monthly_revenue: float
    estimated_monthly_cost: float
    gross_margin_amount: float
    gross_margin_pct: float
    market_acceptance_score: int
    profitability_score: int
    pros: str
    cons: str
    is_recommended: bool


class PricingSimulationResult(BaseModel):
    process_name: str
    complexity: str
    tiers: list[VolumeTierResult]
    monetization_options: list[MonetizationOption]
    recommended_monetization: str
    executive_summary: str
