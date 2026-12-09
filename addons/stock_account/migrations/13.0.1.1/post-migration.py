# Copyright 2020 ForgeFlow <http://www.forgeflow.com>
# Copyright 2020 Andrii Skrypka
# Copyright 2021 Tecnativa - Carlos Dauden
# Copyright 2021 Tecnativa - Sergio Teruel
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html).

import logging

from openupgradelib import openupgrade
from odoo import _
from odoo.tools.float_utils import float_compare, float_is_zero, float_round
from odoo.addons.base.models.ir_model import query_insert

_logger = logging.getLogger(__name__)

# Declare global variant to avoid that it is passed between methods
precision_price = 0


def _prepare_common_svl_vals(move, product):
    return {
        "create_uid": move["write_uid"],
        "create_date": move["date"],
        "write_uid": move["write_uid"],
        "write_date": move["date"],
        "stock_move_id": move["id"],
        "company_id": move["company_id"],
        "product_id": move["product_id"],
        "description": move["reference"] and "%s - %s" % (move["reference"], product.name) or product.name,
        "value": 0.0,
        "unit_cost": 0.0,
        "remaining_qty": 0.0,
        "remaining_value": 0.0,
        "quantity": 0.0,
        "old_product_price_history_id": None,
        "account_move_id": move.get("account_move_id", False),
    }


def _prepare_in_svl_vals(move, quantity, unit_cost, product, is_dropship):
    vals = _prepare_common_svl_vals(move, product)
    vals.update({
        "value": float_round(unit_cost * quantity, precision_digits=precision_price),
        "unit_cost": unit_cost,
        "quantity": quantity,
    })
    if product.cost_method in ("average", "fifo") and not is_dropship:
        vals["remaining_qty"] = quantity
        vals["remaining_value"] = vals["value"]
    return vals


def _prepare_out_svl_vals(move, quantity, unit_cost, product):
    # Quantity is negative for out valuation layers.
    quantity = -quantity
    vals = _prepare_common_svl_vals(move, product)
    vals.update({
        "value": float_round(unit_cost * quantity, precision_digits=precision_price),
        "unit_cost": unit_cost,
        "quantity": quantity,
        "remaining_qty": 0.0,
        "remaining_value": 0.0,
    })
    return vals


def _prepare_man_svl_vals(price_history_rec, previous_price, quantity, company, product):
    diff = price_history_rec["cost"] - previous_price
    value = float_round(diff * quantity, precision_digits=precision_price)
    svl_vals = {
        "create_uid": price_history_rec["write_uid"],
        "create_date": price_history_rec["datetime"],
        "write_uid": price_history_rec["write_uid"],
        "write_date": price_history_rec["datetime"],
        "stock_move_id": None,
        "company_id": company.id,
        "product_id": product.id,
        "description": _("Product value manually modified (from %s to %s)"
                         ) % (previous_price, price_history_rec["cost"]),
        "value": value,
        "unit_cost": 0.0,
        "remaining_qty": 0.0,
        "remaining_value": 0.0,
        "quantity": 0.0,
        "old_product_price_history_id": price_history_rec["id"],
        "account_move_id": price_history_rec.get("account_move_id", False),
    }
    return svl_vals


def get_product_price_history(env, company_id, product_id, real_time):
    minimal_query = """
        {account_move_table}
        SELECT pph.id, pph.company_id, pph.product_id, pph.datetime, pph.cost, {account_move_id} AS account_move_id,
            pph.create_uid, pph.create_date, pph.write_uid, pph.write_date
        FROM product_price_history pph
        {account_move_join}
        WHERE pph.company_id = %s AND pph.product_id = %s
        ORDER BY pph.datetime, pph.id
    """
    account_move_table = ""
    account_move_join = ""
    account_move_id = "NULL"
    args = [company_id, product_id]
    if real_time:
        # link account move for real_time valuation product
        account_move_table = """
        WITH account_move_rel AS (
            SELECT id, create_date
            FROM (
                SELECT id, create_date, COUNT(*) OVER(PARTITION BY create_date) AS qty
                FROM account_move
                WHERE stock_move_id IS NULL
                    AND type = 'entry' AND company_id = %s
            ) foo
            WHERE qty = 1
        )
        """
        account_move_id = "rel.id"
        account_move_join = """
            LEFT JOIN account_move_rel rel ON rel.create_date = pph.create_date
        """
        args = [company_id] + args
    query = minimal_query.format(
        account_move_table=account_move_table,
        account_move_id=account_move_id,
        account_move_join=account_move_join)
    env.cr.execute(query, tuple(args))
    return env.cr.dictfetchall()


def get_stock_moves(env, company_id, product_id, real_time):
    minimal_query = """
        {account_move_table}
        SELECT sm.id, sm.company_id, sm.product_id, sm.date, sm.product_qty, sm.reference,
            COALESCE(sm.price_unit, 0.0) AS price_unit, {account_move_id} AS account_move_id,
            sm.create_uid, sm.create_date, sm.write_uid, sm.write_date,
            CASE WHEN (sl.usage <> 'internal' AND (sl.usage <> 'transit' OR sl.company_id <> sm.company_id))
                   AND (sld.usage = 'internal' OR (sld.usage = 'transit' AND sld.company_id = sm.company_id))
                   THEN 'in'
                 WHEN (sl.usage = 'internal' OR (sl.usage = 'transit' AND sl.company_id = sm.company_id))
                   AND (sld.usage <> 'internal' AND (sld.usage <> 'transit' OR sld.company_id <> sm.company_id))
                   THEN 'out'
                 WHEN sl.usage = 'supplier' AND sld.usage = 'customer' THEN 'dropship'
                 WHEN sl.usage = 'customer' AND sld.usage = 'supplier' THEN 'dropship_return'
                 ELSE 'other'
            END AS move_type
        FROM stock_move sm LEFT JOIN stock_location sl ON sl.id = sm.location_id
            LEFT JOIN stock_location sld ON sld.id = sm.location_dest_id
            {account_move_join}
        WHERE sm.company_id = %s AND sm.product_id = %s
            AND state = 'done'
        ORDER BY sm.date, sm.id
    """
    account_move_table = ""
    account_move_join = ""
    account_move_id = "NULL"
    args = [company_id, product_id]
    if real_time:
        # link account move for real_time valuation product
        account_move_table = """
        WITH account_move_rel AS (
            SELECT id, stock_move_id
            FROM (
                SELECT id, stock_move_id, COUNT(*) OVER(PARTITION BY stock_move_id) AS qty
                FROM account_move
                WHERE stock_move_id IS NOT NULL
                    AND type = 'entry' AND company_id = %s
            ) foo
            WHERE qty = 1
        )
        """
        account_move_id = "rel.id"
        account_move_join = """LEFT JOIN account_move_rel rel ON rel.stock_move_id = sm.id"""
        args = [company_id] + args
    query = minimal_query.format(
        account_move_table=account_move_table,
        account_move_id=account_move_id,
        account_move_join=account_move_join)
    env.cr.execute(query, tuple(args))
    return env.cr.dictfetchall()


@openupgrade.logging()
def generate_stock_valuation_layer(env):
    company_obj = env["res.company"]
    product_obj = env["product.product"]
    svl_obj = env["stock.valuation.layer"]
    companies = env["res.company"].search([])
    products = product_obj.with_context(active_test=False).search([("type", "=", "product")])
    for company in companies:
        _logger.info("Doing svl for company_id {}".format(company.id))
        products = products.with_context(force_company=company.id)
        product_length = len(products)
        batch_size = 5_000_000
        for offset in range(0, product_length, batch_size):
            subproducts = products[offset:offset + batch_size]
            for product in subproducts:
                if product.qty_available <= 0:
                    continue
                value = product.standard_price * product.qty_available
                svl_vals = {
                    "stock_move_id": False,
                    "company_id": company.id,
                    "product_id": product.id,
                    "description": "Product value initialization",
                    "quantity": product.qty_available,
                    "unit_cost": product.standard_price,
                    "value": value,
                    "remaining_qty": product.qty_available,
                    "remaining_value": value,
                }
                svl_obj.create(svl_vals)


@openupgrade.migrate()
def migrate(env, version):
    generate_stock_valuation_layer(env)
    openupgrade.delete_records_safely_by_xml_id(
        env, [
            "stock_account.default_cost_method",
            "stock_account.default_valuation",
            "stock_account.property_stock_account_input_prd",
            "stock_account.property_stock_account_output_prd",
        ]
    )
