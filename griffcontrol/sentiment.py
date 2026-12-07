SCORES = {str(value): value for value in range(-2, 3)}

CATEGORY_LABELS = {
    "valuation": "Valuation",
    "financial_outlook": "Financial outlook",
    "company": "Company and competitive position",
    "industry": "Industry outlook",
    "macro": "Macro environment",
    "catalysts": "Catalyst and timing",
    "risk": "Risk and downside",
    "portfolio_fit": "Portfolio fit",
    "evidence": "Quality of evidence",
}

CORE_SENTIMENT_LABELS = {"overall": "Overall sentiment", **CATEGORY_LABELS}

SENTIMENT_HEADINGS = {
    "overall": "Overall",
    "financial_outlook": "Financial",
    "company": "Company",
    "industry": "Industry",
    "macro": "Macro",
    "catalysts": "Timing",
    "risk": "Risk",
    "portfolio_fit": "Fit",
    "evidence": "Evidence",
}

DRIVER_LABELS = {
    # Valuation
    "valuation.fair_value": "Price versus estimated fair value",
    "valuation.relative_value": "Valuation versus peers or history",
    "valuation.upside_downside": "Upside versus downside at the current price",
    "valuation.sensitivity": "Sensitivity to valuation assumptions",

    # Financial outlook
    "financial_outlook.revenue_growth": "Revenue growth",
    "financial_outlook.margins": "Profitability and margins",
    "financial_outlook.cash_flow": "Cash flow and capital expenditure",
    "financial_outlook.debt": "Debt and refinancing",
    "financial_outlook.earnings_quality": "Earnings quality",

    # Company and competitive position
    "company.business_model": "Business model and revenue durability",
    "company.competitive_advantage": "Competitive advantage",
    "company.market_share": "Market share and pricing power",
    "company.management": "Management and capital allocation",

    # Industry outlook
    "industry.demand": "Sector demand and growth",
    "industry.cycle": "Industry cycle",
    "industry.capacity": "Supply capacity and sector pricing",
    "industry.competition": "Competition and barriers to entry",
    "industry.disruption": "Technological disruption and substitutes",
    "industry.regulation": "Sector-specific regulation",

    # Macro environment
    "macro.growth": "Economic growth",
    "macro.interest_rates": "Interest rates and monetary policy",
    "macro.inflation": "Inflation",
    "macro.exchange_rates": "Exchange rates",
    "macro.credit": "Credit conditions",
    "macro.commodities": "Commodity and energy prices",
    "macro.fiscal_trade_policy": "Fiscal and trade policy",
    "macro.geopolitics": "Geopolitical developments",

    # Catalyst and timing
    "catalysts.events": "Upcoming earnings, launches, or other events",
    "catalysts.repricing": "Likelihood of the market repricing the asset",
    "catalysts.horizon": "Time for the thesis to play out",
    "catalysts.entry_exit": "Timing of entry or exit",

    # Risk and downside
    "risk.execution": "Operational and execution risk",
    "risk.legal_governance": "Company-specific legal or governance risk",
    "risk.thesis_breakers": "Events that could invalidate the thesis",
    "risk.downside_severity": "Severity of the downside scenario",

    # Portfolio fit
    "portfolio_fit.diversification": "Diversification and overlap with holdings",
    "portfolio_fit.concentration": "Sector or asset concentration",
    "portfolio_fit.position_size": "Position size and risk budget",
    "portfolio_fit.mandate": "Fit with the fund mandate",
    "portfolio_fit.opportunity_cost": "Alternative uses of capital",
    "portfolio_fit.liquidity": "Liquidity and trading costs",

    # Quality of evidence
    "evidence.sources": "Reliability of sources",
    "evidence.data_quality": "Completeness and recency of data",
    "evidence.assumptions": "Clarity of assumptions",
    "evidence.scenarios": "Testing of alternative scenarios",
    "evidence.objections": "How well the pitch addressed objections",
}

SENTIMENT_LABELS = {
    "-2": "Strongly weighs against the trade",
    "-1": "Weighs against the trade",
    "0": "Neutral",
    "1": "Supports the trade",
    "2": "Strongly supports the trade",
}

DRIVERS_BY_CATEGORY = {
    category: tuple(
        (code, label)
        for code, label in DRIVER_LABELS.items()
        if code.startswith(f"{category}.")
    )
    for category in CATEGORY_LABELS
}