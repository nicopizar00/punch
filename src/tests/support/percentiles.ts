export const HTTP_PERCENTILE = 90;
export const BROWSER_PERCENTILE = 75;

export type Channel = 'http' | 'browser';

export const percentileFor = (channel: Channel) =>
  channel === 'http' ? HTTP_PERCENTILE : BROWSER_PERCENTILE;
export const trendStat = (p: number) => `p(${p})`;
export const summaryTrendStatsFor = (channel: Channel) =>
  ['avg', 'min', 'med', 'max', trendStat(percentileFor(channel))];
