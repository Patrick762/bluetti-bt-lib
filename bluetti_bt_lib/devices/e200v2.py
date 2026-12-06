from decimal import Decimal

from ..base_devices import BaseDeviceV2
from ..fields import FieldName, UIntField, DecimalField, BoolField


class E200V2(BaseDeviceV2):
    def __init__(self):
        super().__init__(
            [
                DecimalField(FieldName.TIME_REMAINING, 104, 0, 1 / Decimal(60)),
                UIntField(FieldName.DC_OUTPUT_POWER, 140),
                UIntField(FieldName.AC_OUTPUT_POWER, 142),
                UIntField(FieldName.DC_INPUT_POWER, 144),
                UIntField(FieldName.AC_INPUT_POWER, 146),
                DecimalField(FieldName.AC_INPUT_FREQUENCY, 1300, 1),
                DecimalField(FieldName.AC_INPUT_VOLTAGE, 1314, 1),
                DecimalField(FieldName.AC_INPUT_CURRENT, 1315, 1),
                DecimalField(FieldName.AC_OUTPUT_CURRENT, 1432, 1),
                DecimalField(FieldName.AC_OUTPUT_FREQUENCY, 1470, 1),
                DecimalField(FieldName.AC_OUTPUT_VOLTAGE, 1511, 1),
                BoolField(FieldName.AC_OUTPUT_ON, 2011),
                BoolField(FieldName.DC_OUTPUT_ON, 2012),
            ],
        )
