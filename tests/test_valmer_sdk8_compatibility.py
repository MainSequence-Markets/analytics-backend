def test_valmer_discount_curve_cadence_uses_public_storage_class():
    from msm_pricing.time_index.curves.storage import DiscountCurvesStorage
    from valmer_connectors.instruments.curve_bootstrap import (
        configure_valmer_discount_curves_cadence,
    )

    original_cadence = DiscountCurvesStorage.__cadence__
    try:
        configured_storage = configure_valmer_discount_curves_cadence("1h")

        assert configured_storage is DiscountCurvesStorage
        assert DiscountCurvesStorage.__cadence__ == "1h"
    finally:
        DiscountCurvesStorage.__cadence__ = original_cadence
