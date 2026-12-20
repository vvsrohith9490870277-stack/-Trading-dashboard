// Shared Backtest Lab defaults (W54): one place, never literals in components.
export const BACKTEST_LAB_CONFIG=Object.freeze({
 defaultWindow:'5Y',
 windowOrder:Object.freeze(['1Y','3Y','5Y','8Y','15Y','ALL']),
 windowLabels:Object.freeze({'1Y':'1Y','3Y':'3Y','5Y':'5Y','8Y':'8Y','15Y':'15Y+','ALL':'All'}),
 lowSampleThreshold:5,
 pageSize:50,
 csvConfirmRows:5000,
 cacheTtlMs:600000,
 defaultBroker:'groww',
 brokerPresets:Object.freeze(['groww','upstox','fyers','angel','zerodha','none']),
});
export const windowLabel=w=>BACKTEST_LAB_CONFIG.windowLabels[w]??w;
