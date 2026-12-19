import ReactMarkdown from 'react-markdown';
import { remarkIntelligentUI } from './remark';
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import IntelligentUI from './index';
import { calculate, parseWidget, widgetAnnouncement } from './schema';

let mockEnabled = true;
let mockStreaming = false;
const mockSetValue = jest.fn();
jest.mock('recoil', () => ({ useRecoilValue: () => mockEnabled }));
jest.mock('~/store', () => ({ intelligentUI: 'intelligentUI' }));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));
jest.mock('~/Providers', () => ({
  useMessageContext: () => ({ isSubmitting: mockStreaming, isLatestMessage: true, messageId: 'a' }),
}));
jest.mock('~/Providers/ChatFormContext', () => ({
  useOptionalChatFormContext: () => ({ getValues: () => 'draft', setValue: mockSetValue }),
}));

const chart = {
  type: 'chart',
  title: 'Latency',
  labels: ['Mon', 'Tue'],
  series: [{ name: 'p95', values: [-12, 8] }],
};

beforeEach(() => {
  mockEnabled = true;
  mockStreaming = false;
  mockSetValue.mockClear();
});

test('validates bounds and rejects unsupported blocks', () => {
  expect(parseWidget(JSON.stringify(chart))?.type).toBe('chart');
  expect(parseWidget(JSON.stringify({ ...chart, labels: ['Mon'] }))).toBeNull();
  expect(parseWidget(JSON.stringify({ type: 'html', title: 'test', html: '<script>' }))).toBeNull();
  expect(parseWidget(' '.repeat(25000) + JSON.stringify(chart))).toBeNull();
  expect(parseWidget('{"type":"form","title":"t","fields":[]}')).toBeNull();
});

test('only evaluates bounded arithmetic with known inputs', () => {
  expect(calculate('-(A + B) * 2 / .5', [1, 2])).toBe(-12);
  for (const invalid of [
    'A / 0',
    'A + C',
    '(A',
    'A+',
    'A B',
    'alert(1)',
    'A.constructor',
    'A'.repeat(200),
  ]) {
    expect(calculate(invalid, [1])).toBeNull();
  }
});

test('does not dump partial JSON while streaming and preserves malformed text on completion', () => {
  mockStreaming = true;
  const { rerender } = render(<IntelligentUI source={'{"type":'} />);
  expect(screen.getByRole('status').textContent).toBe('com_iui_loading');
  mockStreaming = false;
  rerender(<IntelligentUI source={'{"type":'} />);
  expect(screen.getByText('{"type":')).toBeTruthy();
});

test('switches views and keeps a static data table when disabled', () => {
  const source = JSON.stringify(chart);
  const { rerender, container } = render(<IntelligentUI source={source} />);
  fireEvent.click(screen.getByRole('button', { name: 'com_iui_line' }));
  expect(container.querySelector('polyline')).toBeTruthy();
  fireEvent.change(screen.getByRole('slider'), { target: { value: '0' } });
  expect(screen.getByRole('slider').getAttribute('aria-valuetext')).toContain('Mon');
  fireEvent.click(screen.getByRole('button', { name: 'com_iui_table' }));
  expect(screen.getByRole('table')).toBeTruthy();
  mockEnabled = false;
  rerender(<IntelligentUI source={source} />);
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.getByText('-12')).toBeTruthy();
});

test('updates results locally and only appends to the existing draft on request', () => {
  render(
    <IntelligentUI
      source={JSON.stringify({
        type: 'form',
        title: 'Cost',
        fields: [{ type: 'slider', label: 'Days', min: 1, max: 10, value: 2 }],
        results: [{ label: 'Total', formula: 'A*5' }],
      })}
    />,
  );
  fireEvent.change(screen.getByRole('slider'), { target: { value: '3' } });
  expect(screen.getByText('15')).toBeTruthy();
  expect(mockSetValue).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('com_iui_insert'));
  expect(mockSetValue).toHaveBeenCalledWith(
    'text',
    'draft\nCost\nDays: 3\nTotal: 15',
    expect.anything(),
  );
  fireEvent.click(screen.getByLabelText('com_iui_reset'));
  expect(screen.getByText('10', { selector: 'output' })).toBeTruthy();
});

test('renders labels as text and reveals the explanation after a correct answer', () => {
  const { container } = render(
    <IntelligentUI
      source={JSON.stringify({
        type: 'quiz',
        title: '<img src=x>',
        options: ['x', 'y'],
        answer: 'y',
        explanation: 'Because',
      })}
    />,
  );
  expect(container.querySelector('img')).toBeNull();
  fireEvent.click(screen.getByText('x'));
  expect(screen.queryByText('Because')).toBeNull();
  fireEvent.click(screen.getByText('y'));
  expect(screen.getByText('Because')).toBeTruthy();
});

test('only the assistant markdown plugin converts widget fences', () => {
  const markdown = [
    'Summary',
    '```lsmui',
    JSON.stringify(chart),
    '```',
    '```json',
    '{}',
    '```',
  ].join('\n');
  const { rerender, container } = render(<ReactMarkdown>{markdown}</ReactMarkdown>);
  expect(container.querySelectorAll('pre')).toHaveLength(2);
  rerender(
    <ReactMarkdown
      remarkPlugins={[remarkIntelligentUI]}
      components={
        { 'lsm-widget': IntelligentUI } as React.ComponentProps<typeof ReactMarkdown>['components']
      }
    >
      {markdown}
    </ReactMarkdown>,
  );
  expect(screen.getByRole('region', { name: 'Latency' })).toBeTruthy();
  expect(container.querySelectorAll('pre')).toHaveLength(1);
});

test('multiple choice and free text can be edited before inserting', () => {
  render(
    <IntelligentUI
      source={JSON.stringify({
        type: 'form',
        title: 'Plan',
        fields: [
          { type: 'choice', label: 'Cities', multiple: true, options: ['Paris', 'Rome', 'Milan'] },
          { type: 'text', label: 'Notes' },
        ],
      })}
    />,
  );
  for (const city of ['Paris', 'Rome', 'Milan', 'Rome']) fireEvent.click(screen.getByText(city));
  fireEvent.change(screen.getByLabelText('Notes'), { target: { value: 'Train' } });
  fireEvent.click(screen.getByText('com_iui_insert'));
  expect(mockSetValue).toHaveBeenCalledWith(
    'text',
    'draft\nPlan\nCities: Paris, Milan\nNotes: Train',
    expect.anything(),
  );
});

test('announces titles without narrating JSON or revealing quiz answers', () => {
  const block = ['```lsmui', JSON.stringify(chart), '```'].join('\n');
  expect(widgetAnnouncement('Summary\n' + block + '\nDone')).toBe('Summary\nLatency\nDone');
  expect(widgetAnnouncement('```json\n{}\n```')).toBe('```json\n{}\n```');
});
