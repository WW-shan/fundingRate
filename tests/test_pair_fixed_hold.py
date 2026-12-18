"""Guard causal forecasting and comparable hold cohorts in research replay."""
import math
import numpy as np
from scripts.research.analyze_pair_next_funding import forecast_leg, summarize
from scripts.research.funding_replay_data import HOUR_MS


def test_forecast_ignores_future_interval_changes_and_rates():
    # At 03:00 only regular hourly timestamps 00,01,02,03 are observed.
    past_ts = np.array([0,1,2,3])*HOUR_MS
    past_rates = np.array([.001,.001,.002,.002])
    a=(np.r_[past_ts,4*HOUR_MS,5*HOUR_MS],np.r_[past_rates,.7,-.8])
    b=(np.r_[past_ts,11*HOUR_MS,19*HOUR_MS],np.r_[past_rates,-.9,.9])
    # Entry=04, exit=07: projected 04 and 07 boundary events excluded.
    fa=forecast_leg(a,3*HOUR_MS,4*HOUR_MS,7*HOUR_MS)
    fb=forecast_leg(b,3*HOUR_MS,4*HOUR_MS,7*HOUR_MS)
    assert fa==fb
    assert fa['events']==[5*HOUR_MS,6*HOUR_MS]
    assert fa['cash_rate']==.004


def test_forecast_cannot_infer_interval_from_a_future_event():
    forecast=forecast_leg((np.array([0,8*HOUR_MS]),np.array([.001,.2])),
                          2*HOUR_MS,3*HOUR_MS,11*HOUR_MS)
    assert forecast is None


def test_forecast_nearby_special_event_uses_prior_schedule_cluster():
    # Nearby special settlement changes latest visible rate, not interval to 0h.
    ts=np.array([0,HOUR_MS,2*HOUR_MS,2*HOUR_MS+1000])
    f=forecast_leg((ts,np.array([.001,.001,.001,.002])),
                   2*HOUR_MS+1000,3*HOUR_MS,5*HOUR_MS)
    assert f['interval_h']==1
    assert f['events']==[3*HOUR_MS+1000,4*HOUR_MS+1000]
    assert f['cash_rate']==.004


def test_summary_never_uses_horizon_specific_complete_subset():
    def row(episode,hold_h,common,strict,forecast,pnl):
        return dict(window='train',episode=episode,hold_h=hold_h,
            common_complete_all_holds=common,strict_valid=strict,
            predicted_net36_nonnegative=forecast>=36,predicted_funding_bps=forecast,
            funding_bps=10,price_bps=pnl+26,gross_bps=pnl+36,
            net21_bps=pnl+15,net36_bps=pnl,net50_bps=pnl-14,max_leg_adverse_pct=1)
    rows=[]
    for h in (1,2,4,8):
        rows.append(row('complete',h,True,True,50,3))
        rows.append(row('missing_8h',h,False,h!=8,50,1000))
    summaries=summarize(rows)
    for s in summaries:
        if s['window']=='train':
            assert s['selected_n']==1
            assert s['net36_bps_mean']==3
