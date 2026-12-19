import React, { useState } from 'react';
import { ChartColumn, ChartLine, Table2 } from 'lucide-react';
import { useLocalize } from '~/hooks';
import type { ChartSpec } from './schema';

const colors = ['#0d9488', '#818cf8', '#f59e0b', '#e879a4', '#38bdf8', '#a3b34d'];
const axisNumber = new Intl.NumberFormat(undefined, {
  notation: 'compact',
  maximumSignificantDigits: 3,
});
const modes = [
  ['bar', ChartColumn, 'com_iui_bar'],
  ['line', ChartLine, 'com_iui_line'],
  ['table', Table2, 'com_iui_table'],
] as const;

export function DataTable({ spec }: { spec: ChartSpec }) {
  return (
    <div className="max-h-80 overflow-auto">
      <table className="w-full text-start text-sm tabular-nums">
        <thead>
          <tr>
            <th>{spec.unit}</th>
            {spec.series.map((s, i) => (
              <th key={i} scope="col" className="p-2 text-end">
                {s.name}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {spec.labels.map((label, i) => (
            <tr key={i} className="border-t border-border-light">
              <th scope="row" className="p-2 text-start font-normal">
                {label}
              </th>
              {spec.series.map((s, j) => (
                <td key={j} className="p-2 text-end">
                  {s.values[i]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function Chart({ spec }: { spec: ChartSpec }) {
  const t = useLocalize();
  const [mode, setMode] = useState<ChartSpec['kind'] | 'table'>(spec.kind);
  const [point, setPoint] = useState(spec.labels.length - 1);
  const [hidden, setHidden] = useState<number[]>([]);
  const active = spec.series
    .map((series, i) => ({ ...series, i }))
    .filter((s) => !hidden.includes(s.i));
  const values = active.flatMap((s) => s.values);
  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values) || (low === 0 ? 1 : 0);
  const step = 600 / spec.labels.length;
  const width = (step * 0.76) / active.length;
  const x = (i: number) => (i + 0.5) * step;
  const y = (value: number) => 184 - ((value - low) / (high - low)) * 172;
  return (
    <>
      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 font-medium">{mode !== 'table' && spec.labels[point]}</span>
        <div className="flex rounded-xl bg-surface-secondary p-1">
          {modes.map(([key, Icon, name]) => (
            <button
              key={key}
              type="button"
              title={t(name)}
              aria-label={t(name)}
              className="rounded-lg p-2 aria-pressed:bg-surface-primary aria-pressed:shadow-sm"
              aria-pressed={mode === key}
              onClick={() => setMode(key)}
            >
              <Icon size={17} />
            </button>
          ))}
        </div>
      </div>
      {mode === 'table' ? (
        <DataTable spec={spec} />
      ) : (
        <>
          <div className="flex flex-wrap gap-2">
            {spec.series.map((s, i) => (
              <button
                key={i}
                type="button"
                aria-pressed={!hidden.includes(i)}
                className="flex flex-wrap items-center gap-1.5 rounded-lg px-2 py-1 text-start hover:bg-surface-secondary aria-[pressed=false]:opacity-50"
                onClick={() =>
                  setHidden((prev) =>
                    prev.includes(i)
                      ? prev.filter((v) => v !== i)
                      : prev.length < spec.series.length - 1
                        ? [...prev, i]
                        : prev,
                  )
                }
              >
                <span className="size-2.5 rounded-full" style={{ backgroundColor: colors[i] }} />
                {s.name}{' '}
                <b className="tabular-nums">
                  {s.values[point]} {spec.unit}
                </b>
              </button>
            ))}
          </div>
          <div dir="ltr" className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2">
            <div
              aria-hidden="true"
              className="flex h-44 flex-col justify-between py-0.5 text-end text-xs tabular-nums text-text-secondary"
            >
              {[0, 1, 2, 3, 4].map((i) => (
                <span key={i}>{axisNumber.format(high - (high - low) * (i / 4))}</span>
              ))}
            </div>
            <svg
              viewBox="0 0 600 196"
              preserveAspectRatio="none"
              className="h-44 w-full touch-pan-y"
              aria-hidden="true"
              onPointerMove={selectPoint}
              onPointerDown={selectPoint}
            >
              {[0, 1, 2, 3, 4].map((i) => (
                <path
                  key={i}
                  d={'M0 ' + (12 + i * 43) + 'H600'}
                  stroke="currentColor"
                  opacity=".09"
                />
              ))}
              <path d={'M0 ' + y(0) + 'H600'} stroke="currentColor" opacity=".4" />
              <path
                d={'M' + x(point) + ' 4V192'}
                stroke="currentColor"
                strokeDasharray="4 4"
                opacity=".4"
              />
              {active.map((s, j) => (
                <g key={s.i} fill={colors[s.i]}>
                  {mode === 'line' ? (
                    <>
                      <polyline
                        points={s.values.map((v, i) => x(i) + ',' + y(v)).join(' ')}
                        fill="none"
                        stroke={colors[s.i]}
                        strokeLinejoin="round"
                        strokeWidth="3"
                      />
                      <circle cx={x(point)} cy={y(s.values[point])} r="6" />
                    </>
                  ) : (
                    s.values.map((v, i) => (
                      <rect
                        key={i}
                        x={x(i) + (j - active.length / 2) * width}
                        y={Math.min(y(v), y(0))}
                        width={width * 0.94}
                        height={Math.abs(y(v) - y(0))}
                        rx={Math.min(5, width / 5)}
                        opacity={point === i ? 1 : 0.64}
                      />
                    ))
                  )}
                </g>
              ))}
            </svg>
            <div className="relative col-start-2 h-5 text-xs text-text-secondary">
              {spec.labels.map((label, i) => {
                if (i % Math.ceil(spec.labels.length / 5) !== 0) return null;
                const fraction = 1 / Math.min(5, spec.labels.length);
                const left = Math.min(1 - fraction, Math.max(0, x(i) / 600 - fraction / 2));
                return (
                  <span
                    key={i}
                    title={label}
                    className="absolute truncate text-center"
                    style={{ left: left * 100 + '%', width: fraction * 100 + '%' }}
                  >
                    {label}
                  </span>
                );
              })}
            </div>
            {spec.labels.length > 1 && (
              <input
                type="range"
                min={0}
                max={spec.labels.length - 1}
                aria-label={spec.title}
                aria-valuetext={[
                  spec.labels[point],
                  ...active.map((s) => s.name + ' ' + s.values[point] + ' ' + (spec.unit ?? '')),
                ].join(', ')}
                className="col-start-2 mt-2 w-full accent-teal-600"
                value={point}
                onChange={(e) => setPoint(e.target.valueAsNumber)}
              />
            )}
          </div>
        </>
      )}
    </>
  );

  function selectPoint(event: React.PointerEvent<SVGSVGElement>) {
    const rect = event.currentTarget.getBoundingClientRect();
    const index = Math.floor(((event.clientX - rect.left) / rect.width) * spec.labels.length);
    if (index >= 0 && index < spec.labels.length) setPoint(index);
  }
}
