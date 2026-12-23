"""
Portfolio Benchmarks, Risk Metrics, and Strategy Analytics.

Provides:
- Benchmark comparison (vs SPY, STOXX600, custom indices)
- Risk metrics: Sharpe, Sortino, Max Drawdown, Volatility, Calmar, Beta, Alpha
- Diversification: Herfindahl Index, correlation matrix
- Strategy: rebalancing suggestions, dividend growth analysis
- Investment insights: portfolio health score, risk-adjusted rankings
"""

from datetime import datetime, timedelta
import numpy as np
import pandas as pd
from . import base, misc_fetcher, ticker_fetcher, fx_fetcher
from .api import PortfolioStats, compute_portfolio_series, Period
from .benchmark_fetcher import get_benchmark_prices_from_db
from utils import utils

# Annualized risk-free rate (approximate 10Y government bond yield)
DEFAULT_RISK_FREE_RATE = 0.04

# Common benchmark tickers
BENCHMARKS = {
    'SPY': 'S&P 500',
    'QQQ': 'NASDAQ 100',
    'IWM': 'Russell 2000',
    'VT': 'Total World Stock',
    'EFA': 'MSCI EAFE (Developed ex-US)',
    'EEM': 'MSCI Emerging Markets',
    'AGG': 'US Aggregate Bond',
    'GLD': 'Gold',
}


class PortfolioBenchmark:
    """Compare portfolio performance against benchmark indices."""

    def __init__(self, db_path, start_date=None, end_date=None, step=7,
                 filters=None, filter_kind=None):
        self.db_path = db_path
        self.db_conn = base.BaseDBConnector(db_path)
        self.misc_fetcher = misc_fetcher.MiscFetcher(self.db_conn)
        self.ticker_fetcher = ticker_fetcher.TickerFetcher(self.db_conn)
        self.fx_fetcher = fx_fetcher.FxFetcher(self.db_conn)

        self.end_date = end_date or utils.date2str(datetime.now())
        self.start_date = start_date or self.misc_fetcher.fetch_fst_trans()
        self.step = step
        self.filters = filters
        self.filter_kind = filter_kind

    def _get_portfolio_series(self):
        """Build a time series of portfolio profit and cost values."""
        date_range = list(utils.daterange(self.start_date, self.end_date, self.step))
        if not date_range:
            return pd.DataFrame()
        dates = [utils.date2str(dt) if isinstance(dt, datetime) else dt for dt in date_range]

        df = compute_portfolio_series(
            self.db_path, dates, self.filters, self.filter_kind
        ).copy()
        if len(df) > 0:
            df.index = pd.to_datetime(df.index)
            df = df.sort_index()
        return df

    def _get_portfolio_nav_series(self):
        """Build a time series of portfolio NAV values."""
        df = self._get_portfolio_series()
        return df[['nav']] if not df.empty else df

    def _get_benchmark_prices(self, benchmark_ticker):
        """Return benchmark close prices, preferring the local DB cache."""
        df = get_benchmark_prices_from_db(
            self.db_conn, benchmark_ticker, self.start_date, self.end_date
        )
        if not df.empty:
            return df
        # Fall back to live Yahoo Finance if DB has no data
        try:
            ticker = base.yf.Ticker(benchmark_ticker)
            hist = ticker.history(start=self.start_date, end=self.end_date)
            if hist.empty:
                return pd.DataFrame()
            hist = hist[['Close']].rename(columns={'Close': 'price'})
            hist.index = hist.index.tz_localize(None)
            return hist
        except Exception:
            return pd.DataFrame()

    def compare_performance(self, benchmark_ticker='SPY'):
        """
        Compare portfolio vs benchmark using a PeriodProfitPerc-style approach.

        Portfolio return at each date T:
            (profit(T) - profit(start)) / cost(T)
        This mirrors PeriodProfitPerc: the profit *change* (pure market gain, cancels
        out new capital additions) expressed as % of the current cost basis.

        Benchmark return at each date T:
            bench_price(T) / bench_price(start) - 1
        Simple cumulative return from the same start date.

        Both series start at 0% and grow together without being distorted by
        new capital deployed into the portfolio over time.
        """
        port_df = self._get_portfolio_series()
        bench_df = self._get_benchmark_prices(benchmark_ticker)

        if port_df.empty or bench_df.empty:
            return {'error': 'Insufficient data for comparison'}

        # Align to weekly grid
        port_df = port_df.resample('W-FRI').last().dropna()
        bench_df = bench_df.resample('W-FRI').last().dropna()

        common_idx = port_df.index.intersection(bench_df.index)
        if len(common_idx) < 2:
            return {'error': 'Not enough overlapping dates'}

        port_aligned = port_df.loc[common_idx]
        bench_aligned = bench_df.loc[common_idx]

        # Reference values at the start of the series
        start_profit = float(port_aligned['profit'].iloc[0])
        bench_start_price = float(bench_aligned['price'].iloc[0])

        # Portfolio: profit improvement over cost (PeriodProfitPerc-style, non-annualized)
        port_returns = (
            (port_aligned['profit'] - start_profit) / port_aligned['cost'] * 100
        ).round(2).tolist()

        # Benchmark: simple cumulative % from the same start date
        bench_returns = (
            (bench_aligned['price'] / bench_start_price - 1) * 100
        ).round(2).tolist()

        final_port = port_returns[-1]
        final_bench = bench_returns[-1]

        return {
            'benchmark': benchmark_ticker,
            'benchmark_name': BENCHMARKS.get(benchmark_ticker, benchmark_ticker),
            'dates': [d.strftime('%Y-%m-%d') for d in common_idx],
            'portfolio_return': port_returns,
            'benchmark_return': bench_returns,
            'portfolio_total_return': round(final_port, 2),
            'benchmark_total_return': round(final_bench, 2),
            'outperformance': round(final_port - final_bench, 2),
        }

    def multi_benchmark_comparison(self, benchmarks=None):
        """Compare portfolio against multiple benchmarks at once."""
        benchmarks = benchmarks or ['SPY', 'QQQ', 'AGG']
        results = []
        for b in benchmarks:
            comp = self.compare_performance(b)
            if 'error' not in comp:
                results.append({
                    'benchmark': b,
                    'name': BENCHMARKS.get(b, b),
                    'benchmark_return': comp['benchmark_total_return'],
                    'portfolio_return': comp['portfolio_total_return'],
                    'outperformance': comp['outperformance'],
                })
        return results


class RiskMetrics:
    """
    Compute risk-adjusted performance metrics for the portfolio.

    All return calculations use weekly sampling to balance accuracy and speed.
    """

    def __init__(self, db_path, start_date=None, end_date=None, step=7,
                 risk_free_rate=DEFAULT_RISK_FREE_RATE,
                 filters=None, filter_kind=None):
        self.db_path = db_path
        self.db_conn = base.BaseDBConnector(db_path)
        self.misc_fetcher = misc_fetcher.MiscFetcher(self.db_conn)
        self.risk_free_rate = risk_free_rate

        self.end_date = end_date or utils.date2str(datetime.now())
        self.start_date = start_date or self.misc_fetcher.fetch_fst_trans()
        self.step = step
        self.filters = filters
        self.filter_kind = filter_kind

        self._series = None
        self._returns = None

    def _get_series(self):
        """Cached portfolio series (nav, cost, profit, fee)."""
        if self._series is not None:
            return self._series

        date_range = list(utils.daterange(self.start_date, self.end_date, self.step))
        if not date_range:
            self._series = pd.DataFrame()
            return self._series
        dates = [utils.date2str(dt) if isinstance(dt, datetime) else dt for dt in date_range]
        self._series = compute_portfolio_series(
            self.db_path, dates, self.filters, self.filter_kind
        ).copy()
        if len(self._series) > 0:
            self._series.index = pd.to_datetime(self._series.index)
            self._series = self._series.sort_index()
        return self._series

    def _get_nav_series(self):
        """Cached NAV series."""
        frame = self._get_series()
        return frame[['nav']] if not frame.empty else frame

    def _get_returns(self):
        """Cached periodic returns, excluding cash-flow effects.

        Uses the change in unrealized/realized profit relative to the previous
        cost basis so contributions and withdrawals do not distort returns.
        """
        if self._returns is not None:
            return self._returns
        frame = self._get_series()
        if frame.empty or len(frame) < 2:
            self._returns = pd.Series(dtype=float)
        else:
            self._returns = (
                frame['profit'].diff() / frame['cost'].shift(1)
            ).replace([np.inf, -np.inf], np.nan).dropna()
        return self._returns

    def _aligned_benchmark_returns(self, benchmark_ticker='SPY'):
        """Benchmark returns aligned to the portfolio return dates."""
        returns = self._get_returns()
        frame = self._get_series()
        if returns.empty or frame.empty:
            return None

        try:
            bench_df = get_benchmark_prices_from_db(
                self.db_conn, benchmark_ticker, self.start_date, self.end_date
            )
            if bench_df.empty:
                bench = base.yf.Ticker(benchmark_ticker)
                raw = bench.history(start=self.start_date, end=self.end_date)
                if raw.empty:
                    return None
                raw.index = raw.index.tz_localize(None)
                bench_df = raw[['Close']].rename(columns={'Close': 'price'})

            prices = bench_df['price'].dropna().sort_index()
            if prices.empty:
                return None
            aligned = prices.reindex(prices.index.union(frame.index)).ffill().reindex(frame.index)
            bench_returns = aligned.pct_change()
            return bench_returns.reindex(returns.index)
        except Exception:
            return None

    def volatility(self):
        """Annualized portfolio volatility (standard deviation of returns)."""
        returns = self._get_returns()
        if returns.empty:
            return None
        periods_per_year = 365 / self.step
        return round(float(returns.std() * np.sqrt(periods_per_year)) * 100, 2)

    def sharpe_ratio(self):
        """
        Annualized Sharpe Ratio = (annualized return - risk-free rate) / annualized vol.
        """
        returns = self._get_returns()
        if returns.empty or len(returns) < 2:
            return None

        periods_per_year = 365 / self.step
        ann_return = (1 + returns.mean()) ** periods_per_year - 1
        ann_vol = returns.std() * np.sqrt(periods_per_year)

        if ann_vol == 0:
            return None
        return round(float((ann_return - self.risk_free_rate) / ann_vol), 2)

    def sortino_ratio(self):
        """
        Sortino Ratio — like Sharpe but uses only downside deviation.
        Penalizes negative volatility only.
        """
        returns = self._get_returns()
        if returns.empty or len(returns) < 2:
            return None

        periods_per_year = 365 / self.step
        ann_return = (1 + returns.mean()) ** periods_per_year - 1
        downside = returns.clip(upper=0)

        downside_dev = np.sqrt((downside ** 2).mean()) * np.sqrt(periods_per_year)
        if downside_dev == 0:
            return None
        return round(float((ann_return - self.risk_free_rate) / downside_dev), 2)

    def max_drawdown(self):
        """
        Maximum Drawdown — largest peak-to-trough decline in portfolio value.
        Returns a dict with drawdown %, peak date, and trough date.
        """
        frame = self._get_series()
        returns = self._get_returns()
        if frame.empty or returns.empty or len(frame) < 2:
            return None

        # Unitized equity curve so contributions/withdrawals are not drawdowns.
        equity = (1 + returns).cumprod()
        equity = pd.concat([pd.Series([1.0], index=[frame.index[0]]), equity])
        equity = equity[~equity.index.duplicated(keep='last')].sort_index()
        cummax = equity.cummax()
        drawdown = (equity - cummax) / cummax

        trough_idx = drawdown.idxmin()
        peak_idx = equity[:trough_idx].idxmax()

        return {
            'max_drawdown_pct': round(float(drawdown.min()) * 100, 2),
            'peak_date': peak_idx.strftime('%Y-%m-%d'),
            'trough_date': trough_idx.strftime('%Y-%m-%d'),
            'peak_value': round(float(equity[peak_idx]), 4),
            'trough_value': round(float(equity[trough_idx]), 4),
        }

    def calmar_ratio(self):
        """
        Calmar Ratio = annualized return / |max drawdown|.
        Higher is better — measures return per unit of drawdown risk.
        """
        returns = self._get_returns()
        dd = self.max_drawdown()
        if returns.empty or dd is None or dd['max_drawdown_pct'] == 0:
            return None

        periods_per_year = 365 / self.step
        ann_return = ((1 + returns.mean()) ** periods_per_year - 1) * 100
        return round(float(ann_return / abs(dd['max_drawdown_pct'])), 2)

    def beta(self, benchmark_ticker='SPY'):
        """
        Portfolio Beta vs a benchmark.
        Beta > 1 means more volatile than market; < 1 means less.
        """
        returns = self._get_returns()
        if returns.empty:
            return None

        try:
            bench_returns = self._aligned_benchmark_returns(benchmark_ticker)
            if bench_returns is None:
                return None
            common = returns.index.intersection(bench_returns.dropna().index)
            if len(common) < 5:
                return None
            r_p = returns.loc[common]
            r_b = bench_returns.loc[common]
        except Exception:
            return None

        covar = np.cov(r_p.values, r_b.values)
        if covar[1, 1] == 0:
            return None
        return round(float(covar[0, 1] / covar[1, 1]), 2)

    def alpha(self, benchmark_ticker='SPY'):
        """
        Jensen's Alpha = portfolio return - [Rf + Beta * (Rm - Rf)].
        Positive alpha means outperformance after adjusting for risk.
        """
        returns = self._get_returns()
        b = self.beta(benchmark_ticker)
        if returns.empty or b is None:
            return None

        try:
            bench_returns = self._aligned_benchmark_returns(benchmark_ticker)
            if bench_returns is None:
                return None
            common = returns.index.intersection(bench_returns.dropna().index)
            if len(common) < 5:
                return None
        except Exception:
            return None

        periods_per_year = 365 / self.step
        ann_port_return = (1 + returns.mean()) ** periods_per_year - 1
        ann_bench_return = (1 + bench_returns.loc[common].mean()) ** periods_per_year - 1

        jensen_alpha = ann_port_return - (self.risk_free_rate + b * (ann_bench_return - self.risk_free_rate))
        return round(float(jensen_alpha) * 100, 2)

    def treynor_ratio(self, benchmark_ticker='SPY'):
        """
        Treynor Ratio = (portfolio return - Rf) / Beta.
        Measures return per unit of systematic risk.
        """
        returns = self._get_returns()
        b = self.beta(benchmark_ticker)
        if returns.empty or b is None or b == 0:
            return None

        periods_per_year = 365 / self.step
        ann_return = (1 + returns.mean()) ** periods_per_year - 1
        return round(float((ann_return - self.risk_free_rate) / b), 4)

    def compute_all(self, benchmark_ticker='SPY'):
        """Compute all risk metrics at once."""
        return {
            'volatility_pct': self.volatility(),
            'sharpe_ratio': self.sharpe_ratio(),
            'sortino_ratio': self.sortino_ratio(),
            'max_drawdown': self.max_drawdown(),
            'calmar_ratio': self.calmar_ratio(),
            'beta': self.beta(benchmark_ticker),
            'alpha_pct': self.alpha(benchmark_ticker),
            'treynor_ratio': self.treynor_ratio(benchmark_ticker),
            'benchmark': benchmark_ticker,
            'risk_free_rate': self.risk_free_rate,
            'period': f'{self.start_date} to {self.end_date}',
        }


class DiversificationAnalytics:
    """Analyze portfolio concentration and diversification."""

    def __init__(self, db_path, ref_date=None, filters=None, filter_kind=None):
        self.db_path = db_path
        self.ref_date = ref_date or utils.date2str(datetime.now())
        self.ps = PortfolioStats(db_path, self.ref_date, filters, filter_kind)
        self.df = self.ps.df_portfolio

    def herfindahl_index(self, hue='TICKER'):
        """
        Herfindahl-Hirschman Index (HHI) — measures portfolio concentration.
        Range: 0 to 10000.
        - < 1500: well-diversified
        - 1500-2500: moderate concentration
        - > 2500: highly concentrated
        """
        distrib = self.ps.get_distrib(hue)
        weights = distrib['VALUE'] / distrib['VALUE'].sum()
        hhi = float((weights ** 2).sum() * 10000)
        n_holdings = len(distrib)

        # Normalized HHI (0 = perfectly diversified, 1 = single holding)
        if n_holdings > 1:
            min_hhi = 10000 / n_holdings
            nhhi = (hhi - min_hhi) / (10000 - min_hhi)
        else:
            nhhi = 1.0

        return {
            'hhi': round(hhi, 0),
            'normalized_hhi': round(nhhi, 4),
            'n_holdings': n_holdings,
            'interpretation': (
                'Well diversified' if hhi < 1500 else
                'Moderately concentrated' if hhi < 2500 else
                'Highly concentrated'
            ),
            'hue': hue,
        }

    def concentration_top_n(self, n=5, hue='TICKER'):
        """What % of the portfolio is in the top N holdings?"""
        distrib = self.ps.get_distrib(hue)
        distrib = distrib.sort_values('VALUE', ascending=False)
        total = distrib['VALUE'].sum()
        top_n = distrib.head(n)
        top_pct = float(top_n['VALUE'].sum() / total * 100)

        return {
            'top_n': n,
            'concentration_pct': round(top_pct, 2),
            'holdings': top_n[['LABEL', 'VALUE']].to_dict(orient='records'),
        }

    def diversification_by_dimension(self):
        """HHI across all dimensions: ticker, country, sector, currency."""
        results = {}
        for hue in ['TICKER', 'COUNTRY', 'SECTOR', 'FX']:
            try:
                results[hue.lower()] = self.herfindahl_index(hue)
            except Exception:
                results[hue.lower()] = None
        return results

    def correlation_matrix(self, period_days=365, step=7):
        """
        Compute pairwise return correlations between portfolio holdings.
        Helps identify diversification opportunities.
        """
        tickers = self.df[self.df['N_SHARES'] > 0]['TICKER'].tolist()
        if len(tickers) < 2:
            return {'error': 'Need at least 2 holdings for correlation'}

        start_date = utils.date2str(
            utils.str2date(self.ref_date) - timedelta(days=period_days)
        )

        prices = {}
        for ticker in tickers:
            try:
                t = base.yf.Ticker(ticker)
                hist = t.history(start=start_date, end=self.ref_date)
                if not hist.empty:
                    prices[ticker] = hist['Close'].resample(f'{step}D').last().dropna()
            except Exception:
                continue

        if len(prices) < 2:
            return {'error': 'Not enough price data for correlation'}

        df_prices = pd.DataFrame(prices)
        df_returns = df_prices.pct_change().dropna()

        corr = df_returns.corr()

        # Find most and least correlated pairs
        pairs = []
        tickers_list = corr.columns.tolist()
        for i in range(len(tickers_list)):
            for j in range(i + 1, len(tickers_list)):
                pairs.append({
                    'pair': f'{tickers_list[i]}/{tickers_list[j]}',
                    'correlation': round(float(corr.iloc[i, j]), 3),
                })

        pairs.sort(key=lambda x: x['correlation'])

        return {
            'matrix': {k: {k2: round(float(v), 3) for k2, v in row.items()}
                       for k, row in corr.to_dict().items()},
            'most_correlated': pairs[-3:] if len(pairs) >= 3 else pairs,
            'least_correlated': pairs[:3] if len(pairs) >= 3 else pairs,
        }


class DividendAnalytics:
    """Analyze dividend income trends and growth."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.db_conn = base.BaseDBConnector(db_path)
        self.misc_fetcher = misc_fetcher.MiscFetcher(self.db_conn)

    def annual_dividend_summary(self):
        """Year-by-year dividend income breakdown."""
        start_dt = self.misc_fetcher.fetch_fst_trans()
        end_dt = utils.date2str(datetime.now())

        df_divs = self.misc_fetcher.fetch_dividend_amt(start_dt, end_dt)
        if df_divs.empty:
            return {'years': [], 'message': 'No dividends found'}

        df_divs['YEAR'] = pd.to_datetime(df_divs['DATE']).dt.year
        yearly = df_divs.groupby('YEAR')['AMT'].sum().reset_index()
        yearly.columns = ['year', 'total_dividends']
        yearly['total_dividends'] = yearly['total_dividends'].round(2)

        # YoY growth
        yearly['yoy_growth_pct'] = yearly['total_dividends'].pct_change() * 100
        yearly['yoy_growth_pct'] = yearly['yoy_growth_pct'].round(2)

        return {
            'years': yearly.to_dict(orient='records'),
            'total_lifetime_dividends': round(float(yearly['total_dividends'].sum()), 2),
            'avg_annual_dividends': round(float(yearly['total_dividends'].mean()), 2),
            'avg_yoy_growth_pct': round(float(yearly['yoy_growth_pct'].dropna().mean()), 2)
            if len(yearly) > 1 else None,
        }

    def dividend_by_ticker(self):
        """Total dividends received per ticker, ranked."""
        start_dt = self.misc_fetcher.fetch_fst_trans()
        end_dt = utils.date2str(datetime.now())

        df_divs = self.misc_fetcher.fetch_dividend_amt(start_dt, end_dt)
        if df_divs.empty:
            return []

        by_ticker = df_divs.groupby('TICKER')['AMT'].sum().reset_index()
        by_ticker.columns = ['ticker', 'total_dividends']
        by_ticker = by_ticker.sort_values('total_dividends', ascending=False)
        by_ticker['total_dividends'] = by_ticker['total_dividends'].round(2)

        return by_ticker.to_dict(orient='records')

    def dividend_yield_vs_cost(self):
        """
        Yield on cost — dividends received / cost basis.
        Shows actual income return on money invested.
        """
        start_dt = self.misc_fetcher.fetch_fst_trans()
        end_dt = utils.date2str(datetime.now())

        df_divs = self.misc_fetcher.fetch_dividend_amt(start_dt, end_dt)
        if df_divs.empty:
            return {'yield_on_cost': 0, 'message': 'No dividends found'}

        total_divs = df_divs['AMT'].sum()

        ps = PortfolioStats(self.db_path, end_dt)
        cost = ps.get_cost()

        if cost == 0:
            return {'yield_on_cost': 0}

        yoc = total_divs / cost * 100

        # Annualized yield on cost
        days_invested = (utils.str2date(end_dt) - utils.str2date(start_dt)).days
        if days_invested > 0:
            ann_yoc = yoc * 365 / days_invested
        else:
            ann_yoc = 0

        return {
            'yield_on_cost_pct': round(float(yoc), 2),
            'annualized_yield_on_cost_pct': round(float(ann_yoc), 2),
            'total_dividends': round(float(total_divs), 2),
            'total_cost_basis': round(float(cost), 2),
        }

    def per_ticker_dividends(self, period='ALL', ref_date=None):
        """Per-ticker all-time dividends and annualized yield for a period."""
        ref_dt = ref_date or utils.date2str(datetime.now())
        portfolio_start = self.misc_fetcher.fetch_fst_trans()
        period_obj = Period(period or 'ALL', ref_dt, portfolio_start)
        window_start = utils.date2str(utils.str2date(ref_dt) - period_obj.delta)

        df_divs = self.misc_fetcher.fetch_dividend_amt(portfolio_start, ref_dt)
        if df_divs.empty:
            return {
                'period': period or 'ALL',
                'period_start': window_start,
                'ref_date': ref_dt,
                'rows': [],
            }

        df_divs = df_divs.copy()
        df_divs['DIV_DATE'] = pd.to_datetime(df_divs['DATE'], errors='coerce').dt.strftime('%Y-%m-%d')
        df_divs['AMT'] = pd.to_numeric(df_divs['AMT'], errors='coerce').fillna(0)
        df_divs = df_divs.dropna(subset=['DIV_DATE'])

        by_ticker_all = df_divs.groupby('TICKER')['AMT'].sum()

        ps = PortfolioStats(self.db_path, ref_dt)
        df_port = ps.df_portfolio
        if not df_port.empty:
            df_port = df_port[df_port['N_SHARES'] > 0]
        value_map = dict(zip(df_port['TICKER'], df_port['TOTAL_VALUE'])) if not df_port.empty else {}

        first_trans = self.db_conn.read_query(
            "SELECT TICKER, MIN(DATE(DATE)) as FST_DT FROM `TRANSACTION` GROUP BY TICKER"
        )
        first_map = (
            dict(zip(first_trans['TICKER'], first_trans['FST_DT']))
            if not first_trans.empty else {}
        )

        ref_dt_parsed = utils.str2date(ref_dt)
        rows = []
        for ticker, all_divs in by_ticker_all.items():
            ticker = str(ticker)
            first_dt = first_map.get(ticker)
            eff_start = window_start
            if first_dt and first_dt > eff_start:
                eff_start = first_dt

            ticker_divs = df_divs[
                (df_divs['TICKER'] == ticker) & (df_divs['DIV_DATE'] >= eff_start)
            ]
            period_divs = float(ticker_divs['AMT'].sum())
            n_days = (ref_dt_parsed - utils.str2date(eff_start)).days
            market_value = float(value_map.get(ticker, 0) or 0)

            ann_yield = None
            if market_value > 0 and n_days > 0:
                ann_yield = round(period_divs / market_value * (365.0 / n_days) * 100.0, 2)

            rows.append({
                'ticker': ticker,
                'all_time_dividends': round(float(all_divs), 2),
                'period_dividends': round(period_divs, 2),
                'market_value': round(market_value, 2),
                'annualized_yield_pct': ann_yield,
            })

        rows.sort(key=lambda r: r['all_time_dividends'], reverse=True)
        return {
            'period': period or 'ALL',
            'period_start': window_start,
            'ref_date': ref_dt,
            'rows': rows,
        }


class RebalancingSuggestions:
    """
    Generate portfolio rebalancing recommendations.

    Supports equal-weight and custom target allocations.
    """

    def __init__(self, db_path, ref_date=None):
        self.db_path = db_path
        self.ref_date = ref_date or utils.date2str(datetime.now())
        self.ps = PortfolioStats(db_path, self.ref_date)

    def equal_weight_rebalance(self, hue='TICKER', tolerance_pct=2.0):
        """
        Suggest trades to achieve equal weighting.

        tolerance_pct: only flag positions deviating more than this % from target.
        """
        distrib = self.ps.get_distrib(hue)
        n = len(distrib)
        if n == 0:
            return {'suggestions': [], 'message': 'No holdings found'}

        target_pct = 100.0 / n
        total_value = distrib['VALUE'].sum()
        distrib['current_pct'] = distrib['VALUE'] / total_value * 100
        distrib['target_pct'] = target_pct
        distrib['deviation_pct'] = distrib['current_pct'] - target_pct
        distrib['action_value'] = distrib['deviation_pct'] / 100 * total_value

        # Only flag significant deviations
        significant = distrib[abs(distrib['deviation_pct']) > tolerance_pct]

        suggestions = []
        for _, row in significant.iterrows():
            action = 'SELL' if row['deviation_pct'] > 0 else 'BUY'
            suggestions.append({
                'holding': row['LABEL'],
                'current_pct': round(float(row['current_pct']), 2),
                'target_pct': round(target_pct, 2),
                'deviation_pct': round(float(row['deviation_pct']), 2),
                'action': action,
                'amount': round(abs(float(row['action_value'])), 2),
            })

        suggestions.sort(key=lambda x: abs(x['deviation_pct']), reverse=True)

        return {
            'strategy': 'equal_weight',
            'target_pct': round(target_pct, 2),
            'tolerance_pct': tolerance_pct,
            'total_portfolio_value': round(float(total_value), 2),
            'suggestions': suggestions,
            'drift_score': round(float(significant['deviation_pct'].abs().mean()), 2)
            if len(significant) > 0 else 0,
        }

    def custom_target_rebalance(self, targets, hue='TICKER', tolerance_pct=2.0):
        """
        Suggest trades to match custom target allocations.

        targets: dict like {'AAPL': 20, 'GOOGL': 15, ...} (% allocations)
        """
        distrib = self.ps.get_distrib(hue)
        total_value = distrib['VALUE'].sum()
        distrib['current_pct'] = distrib['VALUE'] / total_value * 100

        suggestions = []
        for _, row in distrib.iterrows():
            label = row['LABEL']
            target = targets.get(label, 0)
            current = float(row['current_pct'])
            deviation = current - target

            if abs(deviation) > tolerance_pct:
                action = 'SELL' if deviation > 0 else 'BUY'
                suggestions.append({
                    'holding': label,
                    'current_pct': round(current, 2),
                    'target_pct': target,
                    'deviation_pct': round(deviation, 2),
                    'action': action,
                    'amount': round(abs(deviation / 100 * total_value), 2),
                })

        # Check for targets not currently held
        held = set(distrib['LABEL'].tolist())
        for label, target in targets.items():
            if label not in held and target > tolerance_pct:
                suggestions.append({
                    'holding': label,
                    'current_pct': 0,
                    'target_pct': target,
                    'deviation_pct': -target,
                    'action': 'BUY',
                    'amount': round(target / 100 * total_value, 2),
                })

        suggestions.sort(key=lambda x: abs(x['deviation_pct']), reverse=True)

        return {
            'strategy': 'custom_target',
            'tolerance_pct': tolerance_pct,
            'total_portfolio_value': round(float(total_value), 2),
            'suggestions': suggestions,
        }


class PortfolioHealthScore:
    """
    Generate an overall portfolio health score (0-100) based on multiple factors.

    Factors:
    - Diversification (HHI)
    - Risk-adjusted returns (Sharpe)
    - Drawdown resilience
    - Income generation (dividend yield)
    """

    def __init__(self, db_path, period='1Y', ref_date=None):
        self.db_path = db_path
        self.ref_date = ref_date or utils.date2str(datetime.now())
        self.period = period

    def _score_diversification(self):
        """Score 0-25 based on HHI."""
        try:
            da = DiversificationAnalytics(self.db_path, self.ref_date)
            hhi = da.herfindahl_index()['hhi']
            # HHI 10000 (1 stock) -> 0 points, HHI < 1000 -> 25 points
            score = max(0, min(25, 25 * (1 - hhi / 5000)))
            return round(score, 1)
        except Exception:
            return 0

    def _score_risk_return(self):
        """Score 0-25 based on Sharpe ratio."""
        try:
            start = utils.date2str(utils.str2date(self.ref_date) - timedelta(days=365))
            rm = RiskMetrics(self.db_path, start, self.ref_date)
            sharpe = rm.sharpe_ratio()
            if sharpe is None:
                return 0
            # Sharpe < 0 -> 0 points, Sharpe >= 2 -> 25 points
            score = max(0, min(25, sharpe * 12.5))
            return round(score, 1)
        except Exception:
            return 0

    def _score_drawdown(self):
        """Score 0-25 based on max drawdown."""
        try:
            start = utils.date2str(utils.str2date(self.ref_date) - timedelta(days=365))
            rm = RiskMetrics(self.db_path, start, self.ref_date)
            dd = rm.max_drawdown()
            if dd is None:
                return 12.5
            mdd = abs(dd['max_drawdown_pct'])
            # MDD 0% -> 25 points, MDD >= 50% -> 0 points
            score = max(0, min(25, 25 * (1 - mdd / 50)))
            return round(score, 1)
        except Exception:
            return 0

    def _score_income(self):
        """Score 0-25 based on dividend yield."""
        try:
            da = DividendAnalytics(self.db_path)
            yoc = da.dividend_yield_vs_cost()
            ann_yoc = yoc.get('annualized_yield_on_cost_pct', 0)
            # 0% yield -> 5 points (not holding divs is ok), >= 5% -> 25 points
            score = max(5, min(25, 5 + ann_yoc * 4))
            return round(score, 1)
        except Exception:
            return 5

    def compute(self):
        """Compute overall health score with component breakdown."""
        diversification = self._score_diversification()
        risk_return = self._score_risk_return()
        drawdown = self._score_drawdown()
        income = self._score_income()

        total = diversification + risk_return + drawdown + income

        if total >= 80:
            grade = 'A'
            summary = 'Excellent — well-diversified with strong risk-adjusted returns'
        elif total >= 65:
            grade = 'B'
            summary = 'Good — solid portfolio with room for minor improvements'
        elif total >= 50:
            grade = 'C'
            summary = 'Average — consider improving diversification or risk management'
        elif total >= 35:
            grade = 'D'
            summary = 'Below average — significant concentration or volatility risks'
        else:
            grade = 'F'
            summary = 'Needs attention — high risk, poor diversification, or negative returns'

        return {
            'total_score': round(total, 1),
            'grade': grade,
            'summary': summary,
            'components': {
                'diversification': {'score': diversification, 'max': 25},
                'risk_adjusted_return': {'score': risk_return, 'max': 25},
                'drawdown_resilience': {'score': drawdown, 'max': 25},
                'income_generation': {'score': income, 'max': 25},
            },
        }


class InvestmentInsights:
    """
    Generate actionable investment insights and advice based on portfolio analysis.
    """

    def __init__(self, db_path, ref_date=None):
        self.db_path = db_path
        self.ref_date = ref_date or utils.date2str(datetime.now())

    def generate_insights(self):
        """Analyze portfolio and return a list of actionable insights."""
        insights = []

        # 1. Concentration risk
        try:
            da = DiversificationAnalytics(self.db_path, self.ref_date)
            hhi_data = da.herfindahl_index()
            top5 = da.concentration_top_n(5)

            if hhi_data['hhi'] > 2500:
                insights.append({
                    'category': 'diversification',
                    'severity': 'high',
                    'title': 'High portfolio concentration',
                    'detail': (
                        f"Your portfolio HHI is {hhi_data['hhi']:.0f} "
                        f"({hhi_data['interpretation']}). "
                        f"Top 5 holdings represent {top5['concentration_pct']:.1f}% of value. "
                        f"Consider adding uncorrelated positions to reduce risk."
                    ),
                })
            elif hhi_data['hhi'] > 1500:
                insights.append({
                    'category': 'diversification',
                    'severity': 'medium',
                    'title': 'Moderate concentration',
                    'detail': (
                        f"Your portfolio HHI is {hhi_data['hhi']:.0f}. "
                        f"Consider gradually diversifying into new sectors or geographies."
                    ),
                })

            # Sector concentration
            sector_hhi = da.herfindahl_index('SECTOR')
            if sector_hhi['hhi'] > 3000:
                insights.append({
                    'category': 'diversification',
                    'severity': 'medium',
                    'title': 'Sector concentration risk',
                    'detail': (
                        f"Sector HHI is {sector_hhi['hhi']:.0f}. "
                        f"Heavy sector concentration increases vulnerability to "
                        f"industry-specific downturns."
                    ),
                })

            # Country concentration
            country_hhi = da.herfindahl_index('COUNTRY')
            if country_hhi['hhi'] > 4000:
                insights.append({
                    'category': 'diversification',
                    'severity': 'low',
                    'title': 'Geographic concentration',
                    'detail': (
                        f"Country HHI is {country_hhi['hhi']:.0f}. "
                        f"Consider international diversification to reduce "
                        f"country-specific risk."
                    ),
                })
        except Exception:
            pass

        # 2. Risk metrics insights
        try:
            start = utils.date2str(utils.str2date(self.ref_date) - timedelta(days=365))
            rm = RiskMetrics(self.db_path, start, self.ref_date)
            vol = rm.volatility()
            sharpe = rm.sharpe_ratio()
            dd = rm.max_drawdown()

            if vol is not None and vol > 25:
                insights.append({
                    'category': 'risk',
                    'severity': 'high',
                    'title': 'High portfolio volatility',
                    'detail': (
                        f"Annualized volatility is {vol}%. "
                        f"Consider adding low-correlation assets (bonds, gold) "
                        f"to reduce overall portfolio volatility."
                    ),
                })

            if sharpe is not None and sharpe < 0:
                insights.append({
                    'category': 'risk',
                    'severity': 'high',
                    'title': 'Negative risk-adjusted returns',
                    'detail': (
                        f"Sharpe ratio is {sharpe} (below 0). "
                        f"The portfolio is underperforming a risk-free asset. "
                        f"Review individual positions for persistent losers."
                    ),
                })

            if dd is not None and dd['max_drawdown_pct'] < -30:
                insights.append({
                    'category': 'risk',
                    'severity': 'medium',
                    'title': 'Significant maximum drawdown',
                    'detail': (
                        f"Max drawdown of {dd['max_drawdown_pct']}% "
                        f"(from {dd['peak_date']} to {dd['trough_date']}). "
                        f"Consider implementing stop-loss levels or hedging strategies."
                    ),
                })
        except Exception:
            pass

        # 3. Dividend insights
        try:
            div_analytics = DividendAnalytics(self.db_path)
            yoc = div_analytics.dividend_yield_vs_cost()
            ann_summary = div_analytics.annual_dividend_summary()

            if yoc.get('annualized_yield_on_cost_pct', 0) > 4:
                insights.append({
                    'category': 'income',
                    'severity': 'positive',
                    'title': 'Strong dividend income',
                    'detail': (
                        f"Annualized yield on cost is "
                        f"{yoc['annualized_yield_on_cost_pct']}%. "
                        f"Your portfolio generates solid passive income."
                    ),
                })

            if (ann_summary.get('avg_yoy_growth_pct') is not None
                    and ann_summary['avg_yoy_growth_pct'] > 10):
                insights.append({
                    'category': 'income',
                    'severity': 'positive',
                    'title': 'Growing dividend income',
                    'detail': (
                        f"Average YoY dividend growth is "
                        f"{ann_summary['avg_yoy_growth_pct']}%. "
                        f"Dividend compounding is working in your favor."
                    ),
                })
        except Exception:
            pass

        if not insights:
            insights.append({
                'category': 'general',
                'severity': 'info',
                'title': 'Portfolio looks healthy',
                'detail': 'No significant issues detected. Keep monitoring regularly.',
            })

        return insights


class BETTracker:
    """Compare user's Romanian stock holdings against BET index top-10 composition."""

    BET_URL = 'https://m.bvb.ro/financialinstruments/indices/indicesprofiles'
    TOP_N = 10
    _CACHE_TTL = 3600  # re-scrape BVB at most once per hour

    # Module-level cache so repeated requests don't block Flask
    _composition_cache = None
    _cache_timestamp = 0.0

    # Fallback composition — refreshed 2026-03-20
    _FALLBACK = [
        {'ticker': 'TLV',  'name': 'Banca Transilvania',    'weight': 20.11},
        {'ticker': 'SNP',  'name': 'OMV Petrom',            'weight': 16.23},
        {'ticker': 'SNG',  'name': 'Romgaz',                'weight': 11.95},
        {'ticker': 'H2O',  'name': 'Hidroelectrica',        'weight': 11.56},
        {'ticker': 'TGN',  'name': 'Transgaz',              'weight':  7.47},
        {'ticker': 'BRD',  'name': 'BRD Groupe SG',         'weight':  6.97},
        {'ticker': 'DIGI', 'name': 'Digi Communications',   'weight':  4.86},
        {'ticker': 'EL',   'name': 'Electrica',             'weight':  4.35},
        {'ticker': 'M',    'name': 'MedLife',               'weight':  3.55},
        {'ticker': 'SNN',  'name': 'Nuclearelectrica',      'weight':  3.48},
    ]

    def __init__(self, db_path):
        self.db_path = db_path
        self.db_conn = base.BaseDBConnector(db_path)

    def _fetch_bet_composition(self):
        """Scrape BET top-10 from BVB mobile website; fall back to hardcoded list.

        Result is cached for _CACHE_TTL seconds so the blocking HTTP request to
        BVB does not starve other Flask endpoints on repeated calls.
        """
        import time
        import requests
        from bs4 import BeautifulSoup
        import re

        now = time.time()
        if BETTracker._composition_cache and (now - BETTracker._cache_timestamp) < BETTracker._CACHE_TTL:
            return BETTracker._composition_cache

        try:
            resp = requests.get(self.BET_URL, timeout=10)
            soup = BeautifulSoup(resp.content, 'html.parser')
            composition = []

            for table in soup.find_all('table'):
                rows_data = []
                for row in table.find_all('tr')[1:]:
                    cols = row.find_all('td')
                    if len(cols) < 2:
                        continue
                    ticker_text = cols[0].get_text(strip=True)
                    if not re.match(r'^[A-Z0-9]{1,6}$', ticker_text):
                        continue
                    try:
                        weight_text = (
                            cols[-1].get_text(strip=True)
                            .replace(',', '.').replace('%', '').strip()
                        )
                        weight = float(weight_text)
                        if 0 < weight < 50:
                            rows_data.append({'ticker': ticker_text, 'weight': weight})
                    except ValueError:
                        continue

                if len(rows_data) >= 5:
                    composition = rows_data
                    break

            if not composition:
                print('BETTracker: scraping returned no data, using fallback')
                result = [{'ticker': c['ticker'], 'weight': c['weight']} for c in self._FALLBACK]
                BETTracker._composition_cache = result
                BETTracker._cache_timestamp = now
                return result

            composition.sort(key=lambda x: x['weight'], reverse=True)
            result = composition[:self.TOP_N]
            BETTracker._composition_cache = result
            BETTracker._cache_timestamp = now
            return result

        except Exception as e:
            print(f'BETTracker: scraping failed ({e}), using fallback')
            result = [{'ticker': c['ticker'], 'weight': c['weight']} for c in self._FALLBACK]
            BETTracker._composition_cache = result
            BETTracker._cache_timestamp = now
            return result

    def get_tracking(self, ref_date=None):
        """Return BET top-10 vs user's Romanian holdings divergence."""
        if ref_date is None:
            ref_date = utils.date2str(datetime.now())

        bet_raw = self._fetch_bet_composition()

        # Normalise weights within the top-N slice so they sum to 100 %
        total_bet_w = sum(c['weight'] for c in bet_raw)
        bet_top10 = [
            {'ticker': c['ticker'], 'bet_weight': round(c['weight'] * 100 / total_bet_w, 2)}
            for c in bet_raw
        ]

        try:
            ps = PortfolioStats(self.db_path, ref_date)
            df = ps.df_portfolio.copy()
        except Exception as e:
            return {'error': f'Failed to load portfolio: {e}'}

        bvb_df = self.db_conn.read_query("SELECT TICKER FROM SECURITY WHERE SRC = 'BVB'")
        bvb_set = set(bvb_df['TICKER'].tolist()) if not bvb_df.empty else set()

        df_ro = df[df['TICKER'].isin(bvb_set)].copy()
        total_ro_nav = df_ro['TOTAL_VALUE'].sum()

        if total_ro_nav > 0:
            df_ro['USER_WEIGHT'] = df_ro['TOTAL_VALUE'] * 100 / total_ro_nav
        else:
            df_ro['USER_WEIGHT'] = 0.0

        user_w = df_ro.set_index('TICKER')['USER_WEIGHT'].to_dict()

        fallback_names = {c['ticker']: c['name'] for c in self._FALLBACK}
        rows = []
        for item in bet_top10:
            t = item['ticker']
            bet_w = item['bet_weight']
            user_w_val = round(user_w.get(t, 0.0), 2)
            rows.append({
                'ticker': t,
                'name': fallback_names.get(t, t),
                'bet_weight': bet_w,
                'user_weight': user_w_val,
                'divergence': round(user_w_val - bet_w, 2),
                'held': t in user_w and user_w[t] > 0,
            })

        missing = [r['ticker'] for r in rows if not r['held']]
        extra = [t for t in user_w if t not in {r['ticker'] for r in rows}]

        divergences = [r['divergence'] for r in rows]
        tracking_error = round(float(np.sqrt(np.mean([d ** 2 for d in divergences]))), 2)

        return {
            'composition': rows,
            'missing_from_top10': missing,
            'extra_holdings': extra,
            'tracking_error': tracking_error,
            'total_romanian_nav': round(float(total_ro_nav), 2),
            'ref_date': ref_date,
        }
