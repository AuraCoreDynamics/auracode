# Domain Rule Pack: Financial, Scientific & Simulation Precision (`financial-and-scientific-math`)

> **Activated by `scoring.json` tags:** `financial-math`, `scientific-precision`, `simulation`

## 1. Core Invariants
1. **Independent Parameter Sensitivity (Anti-Masking):** Every parameter on a simulation model, scoring engine, or financial DTO must independently demonstrate its behavioral effect in unit tests. Boolean override flags that short-circuit or mask downstream parameter calculations are prohibited.
2. **Numerical Precision & Dimensional Scaling Invariance:** Normalized ratios divided by large real-world magnitudes (e.g., `\$200k+` asset valuations or high-dimensional scientific weights) must never underflow to `0.0` due to premature rounding. Preserve `>= 6` decimal places (or `Decimal` / `float64`) in backend calculation engines; defer display rounding (`round(val, 2)`) strictly to the presentation/UI layer.
3. **Zero-Tolerance Fixture Shrinking:** Shrinking realistic domain magnitudes in test fixtures (e.g., reducing `\$200,000` to `\$100`) to hide float underflow or rounding bugs is a critical Rule 12 violation.

