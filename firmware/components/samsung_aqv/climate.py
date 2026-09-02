"""ESPHome climate platform for Samsung AQV-family wall ACs.

Replaces `platform: heatpumpir` + `protocol: samsung_aqv`. Same YAML shape as
any climate_ir platform (name, id, transmitter_id, optional receiver_id).
"""
import esphome.codegen as cg
from esphome.components import climate_ir

AUTO_LOAD = ["climate_ir"]

samsung_aqv_ns = cg.esphome_ns.namespace("samsung_aqv")
SamsungAQVClimate = samsung_aqv_ns.class_("SamsungAQVClimate", climate_ir.ClimateIR)

CONFIG_SCHEMA = climate_ir.climate_ir_with_receiver_schema(SamsungAQVClimate)


async def to_code(config):
    await climate_ir.new_climate_ir(config)
