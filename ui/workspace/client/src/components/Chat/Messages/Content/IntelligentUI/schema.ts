import { z } from 'zod';

const label = z.string().trim().min(1).max(160);
const number = z.number().min(-1e15).max(1e15);
const choices = z
  .array(label)
  .min(2)
  .max(12)
  .refine((items) => new Set(items).size === items.length);
const title = { title: label, description: z.string().max(500).optional() };
const chart = z
  .object({
    ...title,
    type: z.literal('chart'),
    kind: z.enum(['bar', 'line']).default('bar'),
    unit: z.string().max(24).optional(),
    labels: z.array(label).min(1).max(80),
    series: z
      .array(z.object({ name: label, values: z.array(number).min(1).max(80) }))
      .min(1)
      .max(6),
  })
  .refine((c) => c.series.every((s) => s.values.length === c.labels.length));

const field = z.discriminatedUnion('type', [
  z.object({
    type: z.literal('choice'),
    label,
    options: choices,
    multiple: z.boolean().default(false),
  }),
  z.object({ type: z.literal('text'), label }),
  z
    .object({
      type: z.literal('slider'),
      label,
      min: number,
      max: number,
      value: number,
      step: number.positive().default(1),
      unit: z.string().max(24).optional(),
    })
    .refine(
      (f) => f.min < f.max && f.value >= f.min && f.value <= f.max && f.step <= f.max - f.min,
    ),
]);
const form = z
  .object({
    ...title,
    type: z.literal('form'),
    fields: z.array(field).min(1).max(8),
    results: z
      .array(
        z.object({
          label,
          formula: z.string().min(1).max(160),
          unit: z.string().max(24).optional(),
        }),
      )
      .min(1)
      .max(6)
      .optional(),
  })
  .refine((f) => !f.results || f.fields.every((item) => item.type === 'slider'));
const quiz = z
  .object({
    ...title,
    type: z.literal('quiz'),
    options: choices,
    answer: label,
    explanation: z.string().max(1000),
  })
  .refine((q) => q.options.includes(q.answer));

const spec = z.discriminatedUnion('type', [chart, form, quiz]);
export type Widget = z.infer<typeof spec>;
export type ChartSpec = z.infer<typeof chart>;
export type FormSpec = z.infer<typeof form>;
export type QuizSpec = z.infer<typeof quiz>;

export function parseWidget(source: string): Widget | null {
  if (source.length > 24576) return null;
  try {
    const parsed = spec.safeParse(JSON.parse(source));
    return parsed.success ? parsed.data : null;
  } catch {
    return null;
  }
}

// Slider references A..H follow field order. No JavaScript, object access or calls.
export function calculate(formula: string, values: number[]): number | null {
  if (formula.length > 160) return null;
  const tokens = formula.match(/\d+(?:\.\d+)?|\.\d+|\S/g) ?? [];
  let index = 0;
  function primary(): number {
    const token = tokens[index++];
    if (token === '(') {
      const result = sum();
      return tokens[index++] === ')' ? result : NaN;
    }
    if (token === '-') return -primary();
    if (token && /^[A-H]$/.test(token)) return values[token.charCodeAt(0) - 65] ?? NaN;
    return Number(token);
  }
  function product(): number {
    let value = primary();
    while (tokens[index] === '*' || tokens[index] === '/') {
      value = tokens[index++] === '*' ? value * primary() : value / primary();
    }
    return value;
  }
  function sum(): number {
    let value = product();
    while (tokens[index] === '+' || tokens[index] === '-') {
      value = tokens[index++] === '+' ? value + product() : value - product();
    }
    return value;
  }
  const value = sum();
  return index === tokens.length && Number.isFinite(value) ? value : null;
}

export function widgetAnnouncement(text: string) {
  if (!text.includes('lsmui')) return text;
  return text.replace(
    /^ {0,3}(`{3,}|~{3,})lsmui[ \t]*\r?\n([\s\S]*?)^ {0,3}\1[ \t]*\r?$/gm,
    (block, _fence, source) => parseWidget(source)?.title ?? block,
  );
}
