from datetime import datetime, timedelta
import pandas as pd
import numpy as np
from . import fx_fetcher, misc_fetcher, ticker_fetcher, base
from utils import utils



class PortfolioStats:
    def __init__(self, db_path, ref_date, filters=None, filter_kind=None, ref_profit=None, ref_cost=None) -> None:
        self.db_conn = base.BaseDBConnector(db_path)
        self.fx_fetcher = fx_fetcher.FxFetcher(self.db_conn)
        self.misc_fetcher = misc_fetcher.MiscFetcher(self.db_conn)
        self.ticker_fetcher = ticker_fetcher.TickerFetcher(self.db_conn)

        if ref_profit:
            self.ref_profit = ref_profit
        else:
            self.ref_profit = 0
        self.ref_cost = ref_cost

        df_portfolio = self.misc_fetcher.fetch_portfolio_composition(1, ref_date=ref_date)
        
        if filters and filter_kind and filters != 'ALL':
            try:
                df_portfolio = df_portfolio[df_portfolio[filter_kind] == filters]
            except Exception:
                print('filter_kind: ', filter_kind)
        prices = self.ticker_fetcher.fetch_ticker_prices(tickers = df_portfolio.TICKER, ref_date=ref_date)
        ticker_fx = self.ticker_fetcher.fetch_ticker_fx(ref_date=ref_date)

        df_portfolio = pd.merge(df_portfolio, prices, on='TICKER', how='inner')
        df_portfolio = pd.merge(df_portfolio, ticker_fx, on='TICKER', how='left')

        # Fill with 1 on local currency tickers
        df_portfolio["VALUE"] = df_portfolio["VALUE"].fillna(1)
        df_portfolio.loc[df_portfolio.FX == '#NA', "FX"] = "RON"

        df_portfolio['TOTAL_VALUE'] = df_portfolio['N_SHARES'] * df_portfolio['PRICE'] * df_portfolio['VALUE']
        df_portfolio['COST_TOTAL'] = df_portfolio['TOTAL_COST'] + df_portfolio['TOTAL_FEE']
        df_portfolio['PROFIT'] = df_portfolio['TOTAL_VALUE'] - df_portfolio['COST_TOTAL']
        df_portfolio['PROFIT%'] = df_portfolio['PROFIT'] * 100 / df_portfolio['COST_TOTAL']
        df_portfolio = df_portfolio.drop_duplicates(subset=['TICKER', 'COUNTRY'])
        df_portfolio['PORTFOLIO%'] = df_portfolio['TOTAL_VALUE'] * 100 / df_portfolio['TOTAL_VALUE'].sum()

        self.df_portfolio = df_portfolio
        

    def get_fee(self):
        return self.df_portfolio.TOTAL_FEE.sum()

    def get_nav(self):
        return self.df_portfolio.TOTAL_VALUE.sum()
    
    def get_cost(self):
        return self.df_portfolio.TOTAL_COST.sum() + self.get_fee()
    
    def get_profit(self):
        return (self.get_nav() - self.get_cost()) - self.ref_profit
    
    def get_security_info(self, ticker, hue = 'TICKER'):
        if hue == 'TICKER':
            return self.df_portfolio[self.df_portfolio.TICKER == ticker].to_dict(orient='records')
        elif hue in ('COUNTRY', 'FX', 'SECTOR'):
            df_aux = self.df_portfolio[self.df_portfolio[hue] == ticker]
            df_aux = df_aux.groupby(hue)
            df_aux = df_aux.agg({
                'TOTAL_VALUE' : ['sum'],
                'PROFIT' : ['sum']
            }).reset_index()
            df_aux.columns = list(map(lambda x: x[0], df_aux.columns))
            df_aux['PROFIT%'] = df_aux['PROFIT'] * 100 / df_aux['TOTAL_VALUE']
            df_aux['COUNTRY'] = ''
            return df_aux.to_dict(orient='records')


    def get_profit_perc(self):
        ref_cost = self.ref_cost if self.ref_cost else self.get_cost()
        ref_profit = self.ref_profit if self.ref_profit else 0

        return np.round((self.get_nav() - (self.get_cost() + ref_profit)) * 100 / ( ref_cost + 1E-24 ), 1)


    def get_profit_perc_distrib(self):
        return self.df_portfolio[['TICKER', 'PROFIT%']]

    def get_profit_distrib(self):
        return self.df_portfolio[['TICKER', 'PROFIT']]

    def get_distrib(self, hue='TICKER'):

        res_ = self.df_portfolio[['TOTAL_VALUE','TICKER', 'COUNTRY', 'FX', 'SECTOR']]


        res_ = res_.groupby(hue)['TOTAL_VALUE'].sum().reset_index()

        res_['TOTAL_VALUE'] = res_['TOTAL_VALUE'].apply(lambda x: np.round(x, 0))

        res_ = res_.rename(columns={
            'TOTAL_VALUE' : 'VALUE',
            hue : 'LABEL'
        })

        return res_

class Period:
    PERIOD_SIZE_MAP = {
        'M' : timedelta(days=30),
        'Y' : timedelta(days=365),
        'W' : timedelta(days=7),
        'Q' : timedelta(days=90)
    }

    MISC_PERIODS = {'YTD', 'ALL'}

    def __init__(self, period: str, ref_dt: datetime=None, portfolio_start_dt: datetime=None) -> None:
        import re
        REGEX = r'(\d+)(\w+)'
        
        ref_dt = utils.str2date(ref_dt)

        if period not in Period.MISC_PERIODS:
            self.frame_size = re.search(REGEX, period).group(1)
            self.period_size = Period.PERIOD_SIZE_MAP.get(re.search(REGEX, period).group(2))
            self.delta = int(self.frame_size) * self.period_size
        else:
            if period == 'YTD':
                start_dt = ref_dt.replace(month=1, day=1)
                self.delta = ref_dt - start_dt
            elif period == 'ALL':
                start_dt = utils.str2date(portfolio_start_dt)
                self.delta = ref_dt - start_dt
        assert isinstance(self.delta, timedelta)




    

class Metric:
    def __init__(self, name, db_path, period, ref_dt) -> None:
        self.ref_dt = utils.date2str(datetime.now()) if not ref_dt else ref_dt
        portfolio_start_dt = None
        if period == 'ALL' and db_path is not None:
            db_conn = base.BaseDBConnector(db_path)
            misc_fetcher_ = misc_fetcher.MiscFetcher(db_conn)
            portfolio_start_dt = misc_fetcher_.fetch_fst_trans()
        
        print('portfolio_start_dt: ', portfolio_start_dt)
        self.period = Period(period, self.ref_dt, portfolio_start_dt)

        self.db_path = db_path
        
    
    def get_name(self):
        return self.name
    
    def compute(self):
        raise NotImplementedError

    def _period_bounds(self):
        """Resolve (start_date, n_days, held_before_start) for this period and scope."""
        ref_dt = utils.str2date(self.ref_dt)
        start_dt = ref_dt - self.period.delta
        filters = getattr(self, 'filters', None)
        filter_kind = getattr(self, 'filter_kind', None)

        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)
        if filters and filter_kind and filters != 'ALL':
            first_dt_str = fetcher.fetch_fst_trans_on_filter(filters, filter_kind)
        else:
            first_dt_str = fetcher.fetch_fst_trans()
        first_dt = utils.str2date(first_dt_str) if first_dt_str else None

        held_before_start = first_dt is None or first_dt < start_dt
        if first_dt is not None and first_dt > start_dt:
            start_dt = first_dt
        if start_dt > ref_dt:
            start_dt = ref_dt

        n_days = (ref_dt - start_dt).total_seconds() / 86400
        return utils.date2str(start_dt), n_days, held_before_start

class Nav(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('nav', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind
    def compute(self):
        return np.round(PortfolioStats(self.db_path, self.ref_dt, self.filters, self.filter_kind).get_nav())

class CostBasis(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('cost_basis', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind
    def compute(self):
        return np.round(PortfolioStats(self.db_path, self.ref_dt, self.filters, self.filter_kind).get_cost())

class Fee(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('fee', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind

    def compute(self):
        return np.round(
            PortfolioStats(self.db_path, self.ref_dt, self.filters, self.filter_kind).get_fee()
        )

class PeriodProfitVal(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('periodprofitval', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind

    def compute(self):
        start_dt, n_days, held_before_start = self._period_bounds()
        if n_days <= 0:
            return 0.0

        start_profit = 0
        if held_before_start:
            start_profit = PortfolioStats(
                self.db_path, start_dt, self.filters, self.filter_kind
            ).get_profit()

        profit = PortfolioStats(
            self.db_path, self.ref_dt, self.filters, self.filter_kind, ref_profit=start_profit
        ).get_profit()

        return profit * 365 / n_days

class PeriodProfitPerc(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('periodprofitperc', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind

    def compute(self):
        start_dt, n_days, held_before_start = self._period_bounds()
        if n_days <= 0:
            return 0.0

        start_profit = 0
        if held_before_start:
            start_profit = PortfolioStats(
                self.db_path, start_dt, self.filters, self.filter_kind
            ).get_profit()

        end_stats = PortfolioStats(
            self.db_path, self.ref_dt, self.filters, self.filter_kind, ref_profit=start_profit
        )
        profit = end_stats.get_profit()
        ref_cost = end_stats.get_cost()
        if ref_cost <= 0:
            return 0.0

        growth_factor = (ref_cost + profit) / ref_cost
        if growth_factor <= 0:
            return 0.0

        annualized_profit = growth_factor**(365 * 1.0 / n_days) - 1
        return np.round(annualized_profit * 100, 2)

class Profit(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('profit', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind

    def compute(self):
        start_dt, _, held_before_start = self._period_bounds()

        start_profit = 0
        if held_before_start:
            start_profit = PortfolioStats(
                self.db_path, start_dt, self.filters, self.filter_kind
            ).get_profit()

        return np.round(
            PortfolioStats(
                self.db_path, self.ref_dt, self.filters, self.filter_kind, ref_profit=start_profit
            ).get_profit()
        )

class DivYield(Metric):
    def __init__(self,db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('div_yield', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind
    
    def _compute_amt(self):
        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)

        end_dt = self.ref_dt
        start_dt = utils.str2date(end_dt) - self.period.delta
        start_dt = utils.date2str(start_dt)

        if self.filters != 'ALL' and self.filters is not None and self.filter_kind is not None:
            start_dt_filter = fetcher.fetch_fst_trans_on_filter(self.filters, self.filter_kind)
            start_dt_filter = utils.str2date(start_dt_filter)
            if start_dt_filter > utils.str2date(start_dt):
                start_dt = start_dt_filter
                start_dt = utils.date2str(start_dt)

        df_divs = fetcher.fetch_dividend_amt(start_dt=start_dt, end_dt=end_dt)
        print(df_divs)
        if self.filters is not None and self.filter_kind is not None and self.filters != 'ALL':
            df_divs = df_divs[df_divs[self.filter_kind] == self.filters]
        
        return df_divs['AMT'].sum()

    def _compute_avg_portfolio_nav(self):
        start_dt = utils.str2date(self.ref_dt) - self.period.delta
        start_dt = utils.date2str(start_dt)

        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)

        if self.filters != 'ALL' and self.filters is not None and self.filter_kind is not None:
            start_dt_filter = fetcher.fetch_fst_trans_on_filter(self.filters, self.filter_kind)
            start_dt_filter = utils.str2date(start_dt_filter)
            if start_dt_filter > utils.str2date(start_dt):
                start_dt = start_dt_filter
                start_dt = utils.date2str(start_dt)

        date_range = utils.daterange(start_dt, self.ref_dt, step=30)
        navs = list(map(lambda x: PortfolioStats(self.db_path, x, self.filters, self.filter_kind).get_nav(), date_range))
        return np.mean(navs)

    def compute(self):
        div_amt = self._compute_amt()
        avg_port_nav = self._compute_avg_portfolio_nav()
        print(div_amt, avg_port_nav)
        return np.round(div_amt * 100 / (avg_port_nav + 1E-24), 2)


class DivVal(Metric):
    def __init__(self, db_path, period, filters=None, filter_kind=None, ref_dt=None) -> None:
        super().__init__('div_val', db_path, period, ref_dt)
        self.filters = filters
        self.filter_kind = filter_kind

    def compute(self):
        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)

        end_dt = self.ref_dt
        start_dt = utils.str2date(end_dt) - self.period.delta
        start_dt = utils.date2str(start_dt)

        df_divs = fetcher.fetch_dividend_amt(start_dt=start_dt, end_dt=end_dt)
        if self.filters is not None and self.filter_kind is not None:
            df_divs = df_divs[df_divs[self.filter_kind] == self.filters]
        
        return df_divs['AMT'].sum()
        

class DivSecurity(Metric):
    def __init__(self, ticker, db_path) -> None:
        self.ticker = ticker
        self.db_path = db_path

    def compute(self):
        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)

        try:
            res_ = np.round(fetcher.fetch_security_dividend_amt(self.ticker).values[0][0], 2)
        except:
            res_ = 0
        return res_

class PE(Metric):
    def __init__(self, ticker, db_path) -> None:
        self.ticker = ticker
        db_conn = base.BaseDBConnector(db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)

        self.src = fetcher.fetch_security_src(ticker)
    
    def compute(self):
        try:
            if self.src == 'YF':
                ticker = base.yf.Ticker(self.ticker)
                ticker_info = ticker.info
                return np.round(ticker_info.get('forwardPE', 'N/A'), 2)
            elif self.src == 'BVB':
                return np.round(float(ticker_fetcher.get_security_pe_bvb(self.ticker)), 2)
            else:
                return 'N/A'
        except:
            return 'N/A'

class CostBasisSecurity(Metric):
    def __init__(self, ticker, db_path) -> None:
        self.ticker = ticker
        self.db_path = db_path

    def compute(self):
        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)

        try:
            res_ = np.clip(np.round(fetcher.fetch_security_cost_basis_amt(self.ticker).values[0][0], 2), a_min=0, a_max=None)
        except Exception as e:
            print('Error::', e)
            res_ = 0
        return res_

class EquityGainSecurity(Metric):
    def __init__(self, ticker, ref_dt, db_path) -> None:
        self.ticker = ticker
        self.db_path = db_path
        self.ref_dt = ref_dt

    def compute(self):
        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)
        try:
            res_ = np.round(fetcher.fetch_security_equity_gain_amt(self.ticker, self.ref_dt), 2)
        except Exception as e:
            print('Error::', e)
            res_ = 0
        return res_


class EquityAmtSecurity(Metric):
    def __init__(self, ticker, ref_dt, db_path) -> None:
        self.ticker = ticker
        self.db_path = db_path
        self.ref_dt = ref_dt

    def compute(self):
        db_conn = base.BaseDBConnector(self.db_path)
        fetcher = misc_fetcher.MiscFetcher(db_conn=db_conn)
        try:
            res_ = np.round(fetcher.fetch_security_equity_amt(self.ticker, self.ref_dt), 2)
        except Exception as e:
            print('Error::', e)
            res_ = 0
        return res_

def compute_portfolio_series(db_path, dates, filters=None, filter_kind=None):
    """Compute nav/cost/profit/fee for many reference dates in one pass.

    Mirrors PortfolioStats per date (latest price on/before the date, FX
    forward-filled with a 1.0 fallback, tickers without a price dropped) but
    reads the database once instead of per date. Returns a DataFrame indexed
    by the date strings with columns nav, cost, profit, fee.
    """
    date_list = [utils.date2str(d) for d in dates]
    if not date_list:
        return pd.DataFrame(columns=['nav', 'cost', 'profit', 'fee'])

    unique_dates = sorted(set(date_list))
    max_date = unique_dates[-1]
    idx = pd.to_datetime(pd.Index(unique_dates))

    db_conn = base.BaseDBConnector(db_path)
    sql_conn = db_conn._conn

    tx = pd.read_sql(
        """
        SELECT
            t1.TICKER AS TICKER,
            t2.SECTOR AS SECTOR,
            t2.COUNTRY AS COUNTRY,
            t2.FX AS FX,
            DATE(t1.DATE) AS TX_DATE,
            SUM(t1.AMOUNT) AS AMOUNT,
            SUM(t1.AMOUNT * t1.PRICE * t1.FX) AS COST,
            SUM(t1.FEE * t1.FX) AS FEE
        FROM `TRANSACTION` t1
        INNER JOIN `SECURITY` t2 ON t1.TICKER = t2.TICKER
        WHERE DATE(t1.DATE) <= DATE(:max_date)
        GROUP BY t1.TICKER, DATE(t1.DATE)
        """,
        sql_conn,
        params={'max_date': max_date},
    )

    if filters and filter_kind and filters != 'ALL' and filter_kind in tx.columns:
        tx = tx[tx[filter_kind] == filters]
    if tx.empty:
        return pd.DataFrame(
            {'nav': 0.0, 'cost': 0.0, 'profit': 0.0, 'fee': 0.0},
            index=unique_dates,
        )

    tickers = sorted(tx['TICKER'].unique())
    ph = ','.join(f':t{i}' for i in range(len(tickers)))
    params = {f't{i}': tk for i, tk in enumerate(tickers)}
    params['max_date'] = max_date

    prices = pd.read_sql(
        f"""
        SELECT TICKER, DATE(DATE) AS DATE, CLOSE AS PRICE
        FROM `SECURITY_VALUES`
        WHERE DATE(DATE) <= DATE(:max_date)
          AND TICKER IN ({ph})
        """,
        sql_conn,
        params=params,
    )

    fx_rows = pd.read_sql(
        "SELECT CURRENCY_CD, DATE(DATE) AS DATE, VALUE FROM FX",
        sql_conn,
    )

    fx_map = pd.read_sql(
        f"""
        SELECT t1.TICKER AS TICKER, t2.CURRENCY_CD AS CURRENCY_CD
        FROM `SECURITY` t1
        LEFT JOIN `FX_CD` t2 ON t1.FX = t2.FX
        WHERE t1.TICKER IN ({ph})
        """,
        sql_conn,
        params=params,
    )

    def latest_matrix(rows, value_col, key_col='TICKER'):
        mat = pd.DataFrame(index=idx, columns=tickers, dtype=float)
        for key, grp in rows.groupby(key_col):
            if key not in mat.columns:
                continue
            ser = pd.Series(
                pd.to_numeric(grp[value_col], errors='coerce').values,
                index=pd.to_datetime(grp['DATE']),
            ).sort_index()
            ser = ser.groupby(level=0).last()
            combined = ser.reindex(ser.index.union(idx)).ffill()
            mat[key] = combined.reindex(idx)
        return mat

    def cumulative_matrix(col):
        mat = pd.DataFrame(index=idx, columns=tickers, dtype=float)
        for key, grp in tx.groupby('TICKER'):
            ser = pd.Series(
                pd.to_numeric(grp[col], errors='coerce').values,
                index=pd.to_datetime(grp['TX_DATE']),
            ).sort_index()
            ser = ser.groupby(level=0).sum()
            combined = ser.reindex(ser.index.union(idx)).fillna(0.0).cumsum()
            mat[key] = combined.reindex(idx)
        return mat

    price_mat = latest_matrix(prices, 'PRICE')
    shares = cumulative_matrix('AMOUNT')
    cost = cumulative_matrix('COST')
    fee = cumulative_matrix('FEE')

    fx_lookup = {}
    for cur, grp in fx_rows.groupby('CURRENCY_CD'):
        ser = pd.Series(
            pd.to_numeric(grp['VALUE'], errors='coerce').values,
            index=pd.to_datetime(grp['DATE']),
        ).sort_index()
        ser = ser.groupby(level=0).last()
        fx_lookup[cur] = ser.reindex(ser.index.union(idx)).ffill().reindex(idx)

    fx_mat = pd.DataFrame(1.0, index=idx, columns=tickers)
    for _, row in fx_map.iterrows():
        tk = row['TICKER']
        if tk in fx_mat.columns and row['CURRENCY_CD'] in fx_lookup:
            fx_mat[tk] = fx_lookup[row['CURRENCY_CD']].fillna(1.0).values

    has_price = price_mat.notna()
    values = shares.where(has_price, 0.0) * price_mat.fillna(0.0) * fx_mat
    total_cost = cost.where(has_price, 0.0).sum(axis=1)
    total_fee = fee.where(has_price, 0.0).sum(axis=1)

    nav = values.sum(axis=1)
    cost_total = total_cost + total_fee

    return pd.DataFrame(
        {
            'nav': nav.values,
            'cost': cost_total.values,
            'profit': (nav - cost_total).values,
            'fee': total_fee.values,
        },
        index=unique_dates,
    )
