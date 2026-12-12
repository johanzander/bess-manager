import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import MissedValueHeatmap from '../MissedValueHeatmap';

const row = (hour: string, costDifference: number) => ({
  hour,
  date: '2026-10-25',
  buyPrice: 0.3,
  actualKwh: 0,
  optimalKwh: 0,
  costDifference,
  band: null,
});

describe('MissedValueHeatmap', () => {
  it('adds up the repeated hour of an autumn DST day', () => {
    // 03:00 local in Helsinki occurs twice: 00:00 and 01:00 UTC.
    const { container } = render(
      <MissedValueHeatmap
        rows={[row('2026-10-25T00:00:00.000Z', 1), row('2026-10-25T01:00:00.000Z', 2)]}
        timeZone="Europe/Helsinki"
        format={value => value.toFixed(2)}
      />
    );
    const titles = [...container.querySelectorAll('[title]')].map(el => el.getAttribute('title'));
    expect(titles).toContain('2026-10-25 3:00 · hindsight 3.00 cheaper');
  });
});
