import { memo, useId, useRef } from 'react';
import * as Ariakit from '@ariakit/react';
import {
  Check,
  ChevronDown,
  CircleDashed,
  Flag,
  ListChecks,
  Minus,
  TriangleAlert,
  X,
} from 'lucide-react';
import type { ChatPlan, ChatPlanStep } from 'librechat-data-provider';
import { useChatPlanQuery } from '~/data-provider';
import { useLocalize } from '~/hooks';
import { cn } from '~/utils';

const iconButtonClass =
  'flex size-7 shrink-0 items-center justify-center rounded-lg text-text-tertiary transition-colors hover:bg-surface-hover hover:text-text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring-primary';

function ProgressRing({ completed, total }: { completed: number; total: number }) {
  const radius = 7;
  const fraction = total > 0 ? completed / total : 0;
  return (
    <svg className="size-5 -rotate-90" viewBox="0 0 20 20" aria-hidden="true">
      <circle
        cx="10"
        cy="10"
        r={radius}
        className="fill-none stroke-border-medium"
        strokeWidth="2"
      />
      <circle
        cx="10"
        cy="10"
        r={radius}
        pathLength={1}
        strokeDasharray={1}
        strokeDashoffset={1 - fraction}
        className="fill-none stroke-text-secondary transition-[stroke-dashoffset] duration-500 ease-out motion-reduce:transition-none"
        strokeWidth="2"
        strokeLinecap="round"
      />
      <title>{`${completed}/${total}`}</title>
    </svg>
  );
}

function StepGlyph({ step }: { step: ChatPlanStep }) {
  let icon = <CircleDashed className="size-3" />;
  if (step.status === 'completed') {
    icon = <Check className="size-3" strokeWidth={2.5} />;
  } else if (step.status === 'skipped') {
    icon = <Minus className="size-3" />;
  } else if (step.status === 'active') {
    icon = <span className="size-1.5 rounded-full bg-current" />;
  }
  return (
    <span
      aria-hidden="true"
      className={cn(
        'relative z-10 mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border bg-surface-primary-alt',
        step.status === 'completed' &&
          'border-border-medium bg-surface-tertiary text-text-secondary',
        step.status === 'active' && 'border-text-secondary/40 text-text-primary shadow-sm',
        step.status === 'pending' && 'text-text-tertiary',
        step.status === 'skipped' && 'border-border-light text-text-tertiary',
      )}
    >
      {icon}
    </span>
  );
}

function PlanSteps({ plan }: { plan: ChatPlan }) {
  const localize = useLocalize();
  const descriptionId = useId();
  return (
    <ol aria-label={localize('com_ui_plan_steps')} className="relative space-y-0.5">
      {plan.steps.map((step, index) => {
        const noteId = `${descriptionId}-${step.id}`;
        return (
          <li
            key={step.id}
            aria-current={step.status === 'active' ? 'step' : undefined}
            aria-describedby={step.note ? noteId : undefined}
            className={cn(
              'relative flex gap-3 rounded-xl px-2 py-2.5 transition-colors',
              step.status === 'active' && 'bg-surface-hover/70',
            )}
          >
            {index < plan.steps.length - 1 && (
              <span
                aria-hidden="true"
                className={cn(
                  'absolute bottom-[-4px] left-[17px] top-[26px] w-px',
                  step.status === 'completed' ? 'bg-border-medium' : 'bg-border-light',
                )}
              />
            )}
            <StepGlyph step={step} />
            <div className="min-w-0 flex-1">
              <div className="flex items-start gap-2">
                <span
                  className={cn(
                    'min-w-0 flex-1 text-sm leading-5',
                    step.status === 'completed' || step.status === 'skipped'
                      ? 'text-text-secondary'
                      : 'text-text-primary',
                    step.status === 'active' && 'font-medium',
                  )}
                >
                  {step.text}
                </span>
                {step.status === 'active' && (
                  <span className="mt-0.5 shrink-0 rounded-md bg-surface-tertiary px-1.5 py-0.5 text-[10px] font-medium text-text-secondary">
                    {localize('com_ui_plan_step_active')}
                  </span>
                )}
              </div>
              {step.note && (
                <p
                  id={noteId}
                  className="mt-1 whitespace-pre-wrap break-words text-xs leading-5 text-text-tertiary"
                >
                  {step.note}
                </p>
              )}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

/** A quiet, always-available header summary of the conversation's explicit Plan. */
function PlanStatusButton({
  conversationId,
  isSubmitting,
}: {
  conversationId: string;
  isSubmitting: boolean;
}) {
  const localize = useLocalize();
  const popover = Ariakit.usePopoverStore({ placement: 'bottom-end' });
  const disclosureRef = useRef<HTMLButtonElement>(null);
  const { data } = useChatPlanQuery(conversationId, isSubmitting);
  const plan = data?.plan;
  if (!plan) return null;

  const completed = plan.steps.filter(
    (step) => step.status === 'completed' || step.status === 'skipped',
  ).length;
  const active = plan.steps.find((step) => step.status === 'active');
  const title = localize('com_ui_plan_title');
  const status = localize(`com_ui_plan_status_${plan.status}`);
  const summary = active?.text ?? plan.objective;
  const triggerLabel = `${title}: ${status}. ${summary}. ${completed}/${plan.steps.length}`;
  let statusIcon = <Flag className="size-3" aria-hidden="true" />;
  if (plan.status === 'blocked') {
    statusIcon = <TriangleAlert className="size-3" aria-hidden="true" />;
  } else if (plan.status === 'active') {
    statusIcon = (
      <span
        className="size-1.5 animate-pulse rounded-full bg-current motion-reduce:animate-none"
        aria-hidden="true"
      />
    );
  }

  return (
    <>
      <Ariakit.PopoverDisclosure
        ref={disclosureRef}
        store={popover}
        aria-label={triggerLabel}
        data-testid="header-plan-status-button"
        className="group flex h-9 max-w-40 items-center gap-1.5 rounded-xl border border-border-light bg-presentation px-2 text-text-primary shadow-sm transition-colors hover:border-border-medium hover:bg-surface-tertiary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring-primary aria-expanded:border-border-medium aria-expanded:bg-surface-tertiary sm:max-w-52 lg:max-w-64"
      >
        <ProgressRing completed={completed} total={plan.steps.length} />
        <span className="hidden min-w-0 flex-1 truncate text-left text-xs font-medium sm:inline">
          {summary}
        </span>
        <ChevronDown
          aria-hidden="true"
          className="size-3.5 shrink-0 text-text-tertiary transition-transform duration-200 group-aria-expanded:rotate-180 motion-reduce:transition-none"
        />
      </Ariakit.PopoverDisclosure>
      <Ariakit.Popover
        store={popover}
        gutter={10}
        portal
        unmountOnHide
        finalFocus={disclosureRef}
        aria-label={title}
        className={cn(
          'z-[200] flex max-h-[min(40rem,calc(100dvh-5rem))] w-[25rem] max-w-[calc(100vw-1.5rem)] flex-col overflow-hidden rounded-2xl border border-border-medium bg-surface-primary-alt text-text-primary shadow-2xl focus:outline-none',
          'origin-top-right -translate-y-1 scale-[0.98] opacity-0 transition-[opacity,transform] duration-200 ease-out motion-reduce:transition-none',
          'data-[enter]:translate-y-0 data-[enter]:scale-100 data-[enter]:opacity-100',
          'data-[leave]:-translate-y-1 data-[leave]:scale-[0.98] data-[leave]:opacity-0',
        )}
      >
        <div className="flex shrink-0 items-center gap-3 border-b border-border-light/70 px-4 py-3">
          <span className="flex size-8 shrink-0 items-center justify-center rounded-xl bg-surface-tertiary text-text-secondary">
            <ListChecks className="size-4" aria-hidden="true" />
          </span>
          <div className="min-w-0 flex-1">
            <Ariakit.PopoverHeading className="text-sm font-semibold tracking-tight">
              {title}
            </Ariakit.PopoverHeading>
            <p className="mt-0.5 text-[11px] text-text-tertiary">
              {localize('com_ui_plan_progress', { completed, total: plan.steps.length })}
            </p>
          </div>
          <Ariakit.PopoverDismiss
            aria-label={localize('com_ui_collapse')}
            className={iconButtonClass}
          >
            <X className="size-4" aria-hidden="true" />
          </Ariakit.PopoverDismiss>
        </div>

        <div className="min-h-0 overflow-y-auto overscroll-contain px-3 py-3">
          <div className="px-2 pb-3">
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="text-[11px] font-medium uppercase tracking-wider text-text-tertiary">
                {localize('com_ui_plan_objective')}
              </span>
              <span
                className={cn(
                  'inline-flex items-center gap-1 rounded-full border border-border-light px-2 py-0.5 text-[11px] font-medium text-text-secondary',
                  plan.status === 'active' && 'bg-surface-tertiary text-text-primary',
                  plan.status === 'blocked' && 'text-status-warning',
                )}
              >
                {statusIcon}
                {status}
              </span>
            </div>
            <p className="whitespace-pre-wrap break-words text-sm leading-6 text-text-primary">
              {plan.objective}
            </p>
            {plan.note && (
              <p className="mt-2 whitespace-pre-wrap break-words rounded-xl bg-surface-tertiary/60 px-3 py-2 text-xs leading-5 text-text-secondary">
                {plan.note}
              </p>
            )}
          </div>
          <PlanSteps plan={plan} />
        </div>
        <div className="flex shrink-0 items-center justify-between gap-3 border-t border-border-light/70 px-5 py-2.5 text-[11px] text-text-tertiary">
          <span>
            {localize('com_ui_plan_progress_short', { completed, total: plan.steps.length })}
          </span>
          <span className="flex items-center gap-1.5">
            {localize('com_ui_collapse')}
            <kbd className="rounded border border-border-light bg-surface-secondary px-1.5 py-0.5 font-sans text-[10px]">
              {localize('com_ui_escape_key')}
            </kbd>
          </span>
        </div>
      </Ariakit.Popover>
    </>
  );
}

export default memo(PlanStatusButton);
