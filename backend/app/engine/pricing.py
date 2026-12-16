import math
from app.engine.marginal import _single_resource_base_net
from app.engine.optimizer import optimize_human_bot_mix
from app.schemas.pricing import (
    MonetizationOption,
    PricingSimulationRequest,
    PricingSimulationResult,
    VolumeTierResult,
)
from app.schemas.simulation import MixOptimizeRequest


def _default_tiers_for_process(process_demand: float, human_cap: float) -> list[int]:
    """Genera rangos significativos incluyendo saltos de capacidad y volumen objetivo."""
    base_points = [1500, 3000, 6000, 9000, 12000, 18000, 25000]
    # Agregar múltiplos exactos de capacidad humana para evidenciar saltos de recurso
    if human_cap > 0:
        for mult in (1, 2, 4, 6):
            cap_pt = int(round(human_cap * mult))
            if 300 <= cap_pt <= 30000:
                base_points.append(cap_pt)
    target = int(round(process_demand))
    if target > 0:
        base_points.append(target)
    cleaned = sorted({p for p in base_points if p >= 100})
    # Limitar a 8 rangos bien espaciados
    if len(cleaned) > 8:
        step = len(cleaned) / 8
        sampled = [cleaned[int(i * step)] for i in range(8)]
        if target not in sampled:
            sampled[-1] = target
        cleaned = sorted(set(sampled))
    return cleaned


def _evaluate_pipeline_for_volume(
    vol: float, req: PricingSimulationRequest
) -> tuple[int, int, int, float]:
    """Calcula (humanos, bots, solo_humanos, costo_mensual) para el flujo integral de múltiples etapas."""
    assert req.pipeline_stages is not None
    total_humans = 0
    dedicated_bots = 0
    shared_bot_load_units = 0.0
    solo_humans_total = 0
    human_cost_total = 0.0

    for st in req.pipeline_stages:
        stage_vol = vol * st.pass_through_rate
        stage_proc_h = req.process.model_copy(
            update={"expected_monthly_demand": stage_vol, "avg_time_minutes": st.avg_time_minutes}
        )
        stage_proc_b = req.process.model_copy(
            update={"expected_monthly_demand": stage_vol, "avg_time_minutes": st.bot_avg_time_minutes}
        )
        h_cap = _single_resource_base_net(stage_proc_h, req.human_profile)
        b_cap = _single_resource_base_net(stage_proc_b, req.bot_profile)
        eff_stage = stage_vol * (1.0 + req.process.rework_return_rate)

        solo_h = max(1, math.ceil(eff_stage / h_cap)) if h_cap > 0 else 1
        solo_humans_total += solo_h

        role_cost = req.tecnico_monthly_cost if st.human_role == "tecnico" else req.human_profile.monthly_cost

        if st.mode == "human":
            st_h = solo_h
            st_b = 0
        elif st.mode == "bot":
            # El bot absorbe (1 - escalamiento); el resto escala a humano
            esc = req.bot_profile.exception_escalation_rate
            bot_share = eff_stage * (1.0 - esc)
            hum_share = eff_stage * esc
            st_h = math.ceil(hum_share / h_cap) if (hum_share > 1e-6 and h_cap > 0) else 0
            if st.share_bot_pool and b_cap > 0:
                shared_bot_load_units += bot_share / b_cap
                st_b = 0
            else:
                st_b = max(1, math.ceil(bot_share / b_cap)) if b_cap > 0 else 1
        else:
            # Mixto: optimiza sobre la etapa
            mix = optimize_human_bot_mix(
                MixOptimizeRequest(
                    process=stage_proc_b,
                    human_profile=req.human_profile.model_copy(update={"monthly_cost": role_cost}),
                    bot_profile=req.bot_profile,
                    max_humans=500,
                    max_bots=50,
                )
            )
            st_h = mix.optimal_humans
            if st.share_bot_pool and b_cap > 0:
                shared_bot_load_units += mix.bot_handled_demand / b_cap
                st_b = 0
            else:
                st_b = mix.optimal_bots

        total_humans += st_h
        dedicated_bots += st_b
        human_cost_total += st_h * role_cost

    pooled_bots = math.ceil(shared_bot_load_units) if shared_bot_load_units > 1e-6 else 0
    total_bots = dedicated_bots + pooled_bots
    total_cost = human_cost_total + total_bots * req.bot_profile.monthly_cost
    return total_humans, total_bots, solo_humans_total, total_cost


def simulate_pricing_and_tiers(req: PricingSimulationRequest) -> PricingSimulationResult:
    human_cap = _single_resource_base_net(req.process, req.human_profile)
    tiers_max = req.volume_tiers or _default_tiers_for_process(req.process.expected_monthly_demand, human_cap)
    tiers_max = sorted({v for v in tiers_max if v > 0})
    use_pipeline = bool(req.pipeline_stages)

    tier_results: list[VolumeTierResult] = []
    prev_max = 0
    prev_resources = (0, 0)

    for max_vol in tiers_max:
        billable_vol = float(max_vol)
        if use_pipeline:
            opt_h, opt_b, solo_humans, op_cost = _evaluate_pipeline_for_volume(billable_vol, req)
        else:
            proc_copy = req.process.model_copy(update={"expected_monthly_demand": billable_vol})
            eff_demand = billable_vol * (1.0 + req.process.rework_return_rate)
            solo_humans = max(1, math.ceil(eff_demand / human_cap)) if human_cap > 0 else 1
            mix = optimize_human_bot_mix(
                MixOptimizeRequest(
                    process=proc_copy,
                    human_profile=req.human_profile,
                    bot_profile=req.bot_profile,
                    max_humans=500,
                    max_bots=50,
                )
            )
            opt_h = mix.optimal_humans
            opt_b = mix.optimal_bots
            op_cost = mix.total_monthly_cost

        # El costo unitario y precio se prorratean sobre el volumen facturable neto (el retrabajo lo absorbe la operación)
        unit_cost = op_cost / billable_vol if billable_vol > 0 else 0.0
        rec_unit_price = unit_cost / (1.0 - req.target_margin_pct)
        rec_monthly_price = rec_unit_price * billable_vol

        cur_res = (opt_h, opt_b)
        if prev_max == 0:
            jump_note = f"Base inicial: {opt_h}H + {opt_b}B"
        elif cur_res != prev_resources:
            dh = opt_h - prev_resources[0]
            db = opt_b - prev_resources[1]
            jump_note = f"Salto de capacidad ({dh:+d}H, {db:+d}B)"
        else:
            jump_note = "Misma dotación (mayor eficiencia unitaria)"

        tier_results.append(
            VolumeTierResult(
                tier_label=f"{prev_max + 1:,} – {max_vol:,}".replace(",", "."),
                min_volume=prev_max + 1,
                max_volume=max_vol,
                optimal_humans=opt_h,
                optimal_bots=opt_b,
                solo_humans_needed=solo_humans,
                monthly_operational_cost=round(op_cost, 2),
                unit_cost_per_invoice=round(unit_cost, 2),
                recommended_unit_price=round(rec_unit_price, 2),
                recommended_monthly_price=round(rec_monthly_price, 2),
                resource_jump_note=jump_note,
            )
        )
        prev_max = max_vol
        prev_resources = cur_res

    # Evaluar modelos de monetización: la dotación/costo cubre el retrabajo, pero al cliente se cobra solo Q facturable
    billable_target = req.process.expected_monthly_demand
    if use_pipeline:
        target_h, target_b, _, base_cost = _evaluate_pipeline_for_volume(billable_target, req)
    else:
        target_mix = optimize_human_bot_mix(
            MixOptimizeRequest(
                process=req.process,
                human_profile=req.human_profile,
                bot_profile=req.bot_profile,
                max_humans=500,
                max_bots=50,
            )
        )
        target_h = target_mix.optimal_humans
        target_b = target_mix.optimal_bots
        base_cost = target_mix.total_monthly_cost
    unit_cost_target = base_cost / billable_target if billable_target > 0 else 0.0
    target_price_unit = unit_cost_target / (1.0 - req.target_margin_pct)
    target_rev = target_price_unit * billable_target

    is_high_complexity = req.process.complexity in ("alta", "soat_adres_baja", "soat_adres_alta")

    # 1. Tarifa Fija por Factura
    rev_per_inv = target_rev
    # 2. Suscripción Mensual por Rango (prima de estabilidad +5%)
    rev_tier = target_rev * 1.05
    # 3. Modelo Híbrido (Base fija 75% costo + variable 52% ingreso base)
    rev_hybrid = base_cost * 0.75 + (target_rev * 0.52)
    # 4. Porcentaje sobre valor facturado / recaudo (solo sobre volumen facturable al cliente)
    rev_success = billable_target * req.avg_invoice_value * req.success_fee_pct

    raw_options = [
        {
            "model_id": "per_invoice",
            "model_name": "Tarifa Fija por Factura (Transaccional)",
            "rev": rev_per_inv,
            "base_acceptance": 88 if not is_high_complexity else 74,
            "pros": "Transparente para el cliente y proporcional al volumen real.",
            "cons": "Riesgo de margen si llegan cuentas de complejidad atípica sin tarifa diferenciada.",
        },
        {
            "model_id": "tiered_retainer",
            "model_name": "Suscripción Mensual por Rango (Paquete)",
            "rev": rev_tier,
            "base_acceptance": 84 if billable_target >= 3000 else 79,
            "pros": "Ingreso predecible y presupuesto fijo para la IPS/EPS dentro del rango.",
            "cons": "Requiere cláusula clara de salto de rango al superar el tope de facturas.",
        },
        {
            "model_id": "hybrid",
            "model_name": "Híbrido (Base Fija + Variable por Factura)",
            "rev": rev_hybrid,
            "base_acceptance": 90,
            "pros": "Asegura cobertura de costos fijos/RPA y escala margen con el volumen.",
            "cons": "Requiere explicar dos componentes en la propuesta comercial.",
        },
        {
            "model_id": "success_fee",
            "model_name": "% sobre Valor Facturado / Recuperado",
            "rev": rev_success,
            "base_acceptance": 92 if is_high_complexity else 70,
            "pros": "Máxima aceptación y potencial de ingreso en cuentas de alto valor o SOAT-ADRES.",
            "cons": "Flujo de caja sujeto al ciclo de recaudo/auditoría del pagador.",
        },
    ]

    scored: list[MonetizationOption] = []
    best_id = ""
    best_combined = -1.0

    w_prof = req.profitability_weight
    w_acc = 1.0 - w_prof

    for opt in raw_options:
        rev = float(opt["rev"])
        margin_amt = rev - base_cost
        margin_pct = (margin_amt / rev) if rev > 0 else 0.0
        prof_score = max(10, min(100, int(round(margin_pct * 200))))

        # Aceptación dinámica: penaliza si el cobro unitario excede 2.5x el precio objetivo o >5% del valor factura
        unit_price_opt = rev / billable_target if billable_target > 0 else 0.0
        price_ratio = unit_price_opt / target_price_unit if target_price_unit > 0 else 1.0
        ticket_share = unit_price_opt / req.avg_invoice_value if req.avg_invoice_value > 0 else 0.0
        acc_penalty = 0
        if price_ratio > 2.5:
            acc_penalty += min(25, int(round((price_ratio - 2.5) * 4)))
        if ticket_share > 0.05:
            acc_penalty += min(15, int(round((ticket_share - 0.05) * 200)))
        acc_score = max(20, min(98, int(opt["base_acceptance"]) - acc_penalty))

        penalty = 20.0 if acc_score < req.min_acceptance_threshold else 0.0
        combined = w_prof * prof_score + w_acc * acc_score - penalty
        if combined > best_combined:
            best_combined = combined
            best_id = str(opt["model_id"])

        scored.append(
            MonetizationOption(
                model_id=str(opt["model_id"]),
                model_name=str(opt["model_name"]),
                estimated_monthly_revenue=round(rev, 2),
                estimated_monthly_cost=round(base_cost, 2),
                gross_margin_amount=round(margin_amt, 2),
                gross_margin_pct=round(margin_pct, 4),
                market_acceptance_score=acc_score,
                profitability_score=prof_score,
                pros=str(opt["pros"]),
                cons=str(opt["cons"]),
                is_recommended=False,
            )
        )

    rec_name = ""
    for s in scored:
        if s.model_id == best_id:
            s.is_recommended = True
            rec_name = s.model_name

    scope_label = "flujo integral (4 etapas)" if use_pipeline else req.process.complexity
    summary = (
        f"Para {req.process.expected_monthly_demand:,.0f} facturas/mes ({scope_label}), "
        f"la operación óptima requiere {target_h} humano(s) y {target_b} bot(s) "
        f"con un costo unitario de ${unit_cost_target:,.0f}/factura. El modelo recomendado es '{rec_name}'."
    )

    return PricingSimulationResult(
        process_name="Flujo Integral" if use_pipeline else req.process.name,
        complexity=scope_label,
        tiers=tier_results,
        monetization_options=scored,
        recommended_monetization=rec_name,
        executive_summary=summary,
    )
