"""AgriShield AI modular agricultural data schemas."""

from app.schemas.common import (
    DataSourceMetadata,
    DataSourceType,
    GeoCoordinate,
)
from app.schemas.data_quality import (
    DataAvailabilityStatus,
    DataFreshnessStatus,
    DataQualityMetadata,
)
from app.schemas.crop import (
    Crop,
    CropCategory,
    CroppingSeason,
    CropSummary,
    WaterRequirementCategory,
)
from app.schemas.growth_stage import (
    ActiveCropCycle,
    GrowthStageName,
    GrowthStageSpecification,
)
from app.schemas.crop_coefficient import (
    CalendarDateSource,
    CropCoefficientProfile,
    CropGrowthCalendar,
    CropWaterCalculationStatus,
    DailyCropCoefficient,
    DailyCropEvapotranspiration,
    Fao56GrowthStage,
    KcDeterminationMethod,
    PeriodCropWaterSummary,
)
from app.schemas.location import (
    Block,
    District,
    LocationLevel,
    LocationReference,
    State,
    Village,
)
from app.schemas.risk import (
    AgriculturalRiskAssessment,
    AssessmentMethodology,
    RiskCategory,
    RiskFactorContribution,
    RiskSeverityLevel,
)
from app.schemas.soil import (
    ModelledSoilProfile,
    MoistureMeasurementType,
    SoilDepthInterval,
    SoilDepthProfileSummary,
    SoilMoistureReading,
    SoilProfile,
    SoilPropertyDepthObservation,
    SoilPropertyLayer,
    SoilStatisticSet,
    SoilTextureClass,
)
from app.schemas.soil_water import (
    CropRootingProfile,
    DailySoilWaterBalance,
    InitialConditionSourceType,
    InitialScenarioPreset,
    InitialSoilWaterCondition,
    PeriodSoilWaterSummary,
    RootZoneWaterState,
    SoilHydraulicProperties,
    SoilWaterCalculationStatus,
    SoilWaterStressStatus,
)
from app.schemas.irrigation import (
    DailyIrrigationSchedulePoint,
    IrrigationCalculationStatus,
    IrrigationEfficiency,
    IrrigationEfficiencySource,
    IrrigationMethod,
    IrrigationRecommendationResponse,
    IrrigationRequirement,
    IrrigationScenario,
    IrrigationSchedule,
    IrrigationTriggerAssessment,
    IrrigationTriggerStatus,
)
from app.schemas.water import (
    GroundwaterLevelReading,
    ReservoirStatus,
    WaterDemandSupplyBalance,
    WaterSourceType,
)
from app.schemas.water_supply import (
    DailyWaterSupplyPoint,
    SupplyDataBasis,
    WaterAllocationLimit,
    WaterAvailabilityStatus,
    WaterDeficit,
    WaterDeliveryConstraint,
    WaterDemand,
    WaterSource,
    WaterSourceType as WaterSupplySourceType,
    WaterSupplyAssessment,
    WaterSupplyRecord,
    WaterSupplyScenario,
)
from app.schemas.water_balance import (
    DailyEt0Result,
    DailyRainfallBalance,
    Et0InputCompleteness,
    PeriodWaterBalance,
    WaterBalanceCalculationStatus,
    WaterBalanceDataSource,
)
from app.schemas.weather import (
    HistoricalWeatherPoint,
    HistoricalWeatherSeries,
    WeatherForecastPoint,
    WeatherForecastSeries,
    WeatherObservation,
)

__all__ = [
    # Common & Data Quality
    "DataSourceMetadata",
    "DataSourceType",
    "GeoCoordinate",
    "DataAvailabilityStatus",
    "DataFreshnessStatus",
    "DataQualityMetadata",
    # Location
    "LocationLevel",
    "Village",
    "Block",
    "District",
    "State",
    "LocationReference",
    # Crop
    "CropCategory",
    "CroppingSeason",
    "WaterRequirementCategory",
    "Crop",
    "CropSummary",
    # Growth Stage
    "GrowthStageName",
    "GrowthStageSpecification",
    "ActiveCropCycle",
    # Crop Coefficients & ETc
    "Fao56GrowthStage",
    "KcDeterminationMethod",
    "CalendarDateSource",
    "CropWaterCalculationStatus",
    "CropCoefficientProfile",
    "CropGrowthCalendar",
    "DailyCropCoefficient",
    "DailyCropEvapotranspiration",
    "PeriodCropWaterSummary",
    # Weather
    "HistoricalWeatherPoint",
    "HistoricalWeatherSeries",
    "WeatherObservation",
    "WeatherForecastPoint",
    "WeatherForecastSeries",
    # Soil
    "SoilTextureClass",
    "MoistureMeasurementType",
    "SoilDepthInterval",
    "SoilStatisticSet",
    "SoilPropertyDepthObservation",
    "SoilPropertyLayer",
    "SoilDepthProfileSummary",
    "ModelledSoilProfile",
    "SoilProfile",
    "SoilMoistureReading",
    # Root-Zone Soil Water & Hydraulics
    "SoilWaterCalculationStatus",
    "SoilWaterStressStatus",
    "InitialConditionSourceType",
    "InitialScenarioPreset",
    "SoilHydraulicProperties",
    "CropRootingProfile",
    "InitialSoilWaterCondition",
    "RootZoneWaterState",
    "DailySoilWaterBalance",
    "PeriodSoilWaterSummary",
    # Irrigation Decision Support
    "IrrigationMethod",
    "IrrigationTriggerStatus",
    "IrrigationCalculationStatus",
    "IrrigationEfficiencySource",
    "IrrigationEfficiency",
    "IrrigationTriggerAssessment",
    "IrrigationRequirement",
    "DailyIrrigationSchedulePoint",
    "IrrigationSchedule",
    "IrrigationScenario",
    "IrrigationRecommendationResponse",
    # Water
    "WaterSourceType",
    "ReservoirStatus",
    "GroundwaterLevelReading",
    "WaterDemandSupplyBalance",
    # Water Availability & Supply Constraints
    "WaterSupplySourceType",
    "WaterAvailabilityStatus",
    "SupplyDataBasis",
    "WaterSource",
    "WaterSupplyRecord",
    "WaterAllocationLimit",
    "WaterDeliveryConstraint",
    "WaterDemand",
    "WaterDeficit",
    "DailyWaterSupplyPoint",
    "WaterSupplyScenario",
    "WaterSupplyAssessment",
    # Water Balance & ET0
    "WaterBalanceCalculationStatus",
    "WaterBalanceDataSource",
    "Et0InputCompleteness",
    "DailyEt0Result",
    "DailyRainfallBalance",
    "PeriodWaterBalance",
    # Risk
    "RiskCategory",
    "RiskSeverityLevel",
    "AssessmentMethodology",
    "RiskFactorContribution",
    "AgriculturalRiskAssessment",
]
