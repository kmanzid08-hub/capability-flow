import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  ArrowLeft,
  ArrowRight,
  LoaderCircle,
  Paperclip,
  Pencil,
  RefreshCw,
  Save,
  Send,
  Trophy,
  XCircle
} from "lucide-react";
import React from "react";
import {
  useNavigate,
  useParams
} from "react-router-dom";
import { localDateTimeInput } from "../lib/dates";

import {
  Button,
  Field,
  TextArea
} from "../components/ui";
import { api } from "../lib/api";
import type {
  Opportunity,
  OpportunityAnalysis,
  OpportunityRole,
  RetrievalCoverage
} from "../types";


import { StatusBadge } from "../components/StatusBadge";
import { EmptyState, ScoreRing } from "../features/opportunities/display";
import type { WorkspaceTab } from "../features/opportunities/shared";
import { formatDate, percent } from "../features/opportunities/shared";
import { qk } from "../lib/queryKeys";
import { useWorkspace } from "../lib/workspace";

import { analyzeOpportunityWithRecovery } from "../features/opportunities/analysisRecovery";
import { GapsPanel } from "../features/opportunities/GapsPanel";
import { IntakeForm } from "../features/opportunities/IntakeForm";
import { RecommendedTeams } from "../features/opportunities/RecommendedTeams";
import { RoleWorkspace } from "../features/opportunities/RoleWorkspace";
import { SourcesPanel } from "../features/opportunities/SourcesPanel";
const wrapper = "cf-page";
export function OpportunityPage() {
  const { opportunityId } =
    useParams();
  const queryClient =
    useQueryClient();
  const navigate = useNavigate();
  const { canWrite, canManage } = useWorkspace();

  const [tab, setTab] =
    React.useState<WorkspaceTab>(
      "overview",
    );

  const [selectedRoleId, setSelectedRoleId] = React.useState("");

  const [editingDetails, setEditingDetails] =
    React.useState(false);
  const [detailsForm, setDetailsForm] =
    React.useState({
      title: "",
      client_name: "",
      reference_number: "",
      deadline_at: "",
      source_url: "",
      description: "",
      internal_notes: "",
      outcome_notes: "",
    });

  const opportunityQuery =
    useQuery({
      queryKey: qk("opportunity", opportunityId),
      queryFn: () =>
        api<Opportunity>(
          `/opportunities/${opportunityId}`,
        ),
      enabled:
        Boolean(opportunityId),
      refetchInterval: (query) => query.state.data?.status === "analyzing" ? 5000 : false,
    });

  const shouldLoadAnalysis =
    Boolean(
      opportunityId &&
      opportunityQuery.data &&
      opportunityQuery.data.status !==
      "new",
    );

  const analysisQuery =
    useQuery({
      queryKey: qk("opportunity-analysis", opportunityId),
      queryFn: () =>
        api<OpportunityAnalysis>(
          `/opportunities/${opportunityId}/analysis`,
        ),
      enabled: shouldLoadAnalysis,
      refetchInterval: (query) => query.state.data && ["queued", "fetching", "extracting", "analyzing", "matching", "building_team"].includes(query.state.data.status) ? 5000 : false,
      retry: false,
    });

  const rolesQuery = useQuery({
    queryKey: qk("opportunity-roles", opportunityId),
    queryFn: () =>
      api<OpportunityRole[]>(
        `/opportunities/${opportunityId}/roles`,
      ),
    enabled:
      Boolean(
        opportunityId &&
        ["complete", "needs_review"].includes(
          analysisQuery.data?.status ?? "",
        ),
      ),
  });

  const retrievalCoverageQuery = useQuery({
    queryKey: qk("opportunity-retrieval-coverage", opportunityId),
    queryFn: () => api<RetrievalCoverage>(`/opportunities/${opportunityId}/retrieval-coverage`),
    enabled: Boolean(opportunityId && tab === "overview" &&
      analysisQuery.data?.analysis_diagnostics?.retrieval?.enabled),
    refetchInterval: 60000,
    retry: false,
  });

  const updateStatus =
    useMutation({
      mutationFn: (
        status:
          | "pursuing"
          | "not_pursuing"
          | "submitted"
          | "won"
          | "lost"
          | "archived",
      ) =>
        api<Opportunity>(
          `/opportunities/${opportunityId}`,
          {
            method: "PATCH",
            body: JSON.stringify({
              status,
              outcome_notes:
                status === "won" || status === "lost"
                  ? detailsForm.outcome_notes || null
                  : undefined,
            }),
          },
        ),
      onSuccess: (opportunity) => {
        queryClient.setQueryData(
          qk("opportunity", opportunityId),
          opportunity,
        );
        queryClient.invalidateQueries({
          queryKey: qk("opportunities"),
        });
      },
    });

  const saveDetails =
    useMutation({
      mutationFn: () =>
        api<Opportunity>(
          `/opportunities/${opportunityId}`,
          {
            method: "PATCH",
            body: JSON.stringify({
              title: detailsForm.title,
              client_name: detailsForm.client_name || null,
              reference_number:
                detailsForm.reference_number || null,
              deadline_at: detailsForm.deadline_at
                ? new Date(
                  detailsForm.deadline_at,
                ).toISOString()
                : null,
              source_url: detailsForm.source_url || null,
              description: detailsForm.description || null,
              internal_notes:
                detailsForm.internal_notes || null,
              outcome_notes:
                detailsForm.outcome_notes || null,
            }),
          },
        ),
      onSuccess: (opportunity) => {
        queryClient.setQueryData(
          qk("opportunity", opportunityId),
          opportunity,
        );
        queryClient.invalidateQueries({
          queryKey: qk("opportunities"),
        });
        setEditingDetails(false);
      },
    });

  const reanalyze =
    useMutation({
      mutationFn: async (reuseVersion?: number) => {
        if (!opportunityId) {
          throw new Error("Opportunity is unavailable.");
        }
        return analyzeOpportunityWithRecovery(opportunityId, undefined, reuseVersion);
      },

      onSettled: () => {
        queryClient.invalidateQueries({
          queryKey: qk("opportunity", opportunityId),
        });
        queryClient.invalidateQueries({
          queryKey: qk("opportunity-analysis", opportunityId),
        });
        queryClient.invalidateQueries({
          queryKey: qk("opportunity-roles", opportunityId),
        });
        queryClient.invalidateQueries({
          queryKey: qk("opportunity-teams", opportunityId),
        });
        queryClient.invalidateQueries({
          queryKey: qk("opportunity-gaps", opportunityId),
        });
        queryClient.invalidateQueries({ queryKey: qk("opportunities") });
        queryClient.invalidateQueries({ queryKey: qk("role-matches", opportunityId) });
      },
    });

  const opportunity =
    opportunityQuery.data;

  React.useEffect(() => {
    if (!opportunity || editingDetails) {
      return;
    }

    setDetailsForm({
      title: opportunity.title ?? "",
      client_name: opportunity.client_name ?? "",
      reference_number: opportunity.reference_number ?? "",
      deadline_at: localDateTimeInput(opportunity.deadline_at),
      source_url: opportunity.source_url ?? "",
      description: opportunity.description ?? "",
      internal_notes: opportunity.internal_notes ?? "",
      outcome_notes: opportunity.outcome_notes ?? "",
    });
  }, [opportunity, editingDetails]);

  if (opportunityQuery.isLoading) {
    return (
      <div className={wrapper}>
        Loading opportunity…
      </div>
    );
  }

  if (
    opportunityQuery.error ||
    !opportunity ||
    !opportunityId
  ) {
    return (
      <div className={wrapper}>
        <p className="rounded-xl bg-red-50 p-4 text-sm text-red-700">
          {opportunityQuery.error?.message ??
            "Opportunity not found"}
        </p>
      </div>
    );
  }

  const analysis =
    analysisQuery.data;
  const roles =
    rolesQuery.data ?? [];

  const activeRole = roles.find((role) => role.id === selectedRoleId) ?? roles[0];

  const tabs: {
    id: WorkspaceTab;
    label: string;
    count?: number;
  }[] = [
      {
        id: "overview",
        label: "Overview",
      },
      {
        id: "roles",
        label: "Roles & matches",
        count: roles.length,
      },
      {
        id: "teams",
        label: "Recommended teams",
      },
      {
        id: "gaps",
        label: "Capability gaps",
      },
      {
        id: "sources",
        label: "Sources",
      },
    ];

  return (
    <div className={wrapper}>
      <button
        type="button"
        onClick={() =>
          navigate(
            "/opportunities",
          )
        }
        className="mb-5 inline-flex items-center gap-2 text-sm text-slate-500 hover:text-ink"
      >
        <ArrowLeft size={16} />
        Opportunities
      </button>

      <section className="cf-opportunity-hero overflow-hidden">
        <div className="p-7 md:p-9">
          <div className="flex flex-col justify-between gap-6 lg:flex-row lg:items-start">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge
                  value={opportunity.status === "ready" &&
                    !(analysis?.analysis_diagnostics?.readiness && analysis.readiness_score === 100)
                    ? "needs_review" : opportunity.status}
                  label={opportunity.status === "ready"
                    ? analysis?.analysis_diagnostics?.readiness && analysis.readiness_score === 100
                      ? "Verified staffing" : "Staffing needs review"
                    : undefined}
                />

                {analysis && (
                  <StatusBadge
                    value={
                      analysis.status
                    }
                  />
                )}

                {analysis && (
                  <span className="text-xs text-white/35">
                    Analysis v
                    {analysis.version}
                  </span>
                )}
              </div>

              <h1 className="mt-4 max-w-4xl font-serif text-4xl leading-tight md:text-5xl">
                {opportunity.title}
              </h1>

              <p className="mt-3 text-white/55">
                {opportunity.client_name ||
                  "Client not identified"}
                {opportunity.reference_number
                  ? ` · ${opportunity.reference_number}`
                  : ""}
              </p>

              {analysis?.extracted_summary && (
                <details className="mt-4 max-w-3xl">
                  <summary className="text-xs text-slate-500 cursor-pointer">Analysis summary</summary>
                  <p className="mt-3 text-sm leading-7 text-slate-600">{analysis.extracted_summary}</p>
                </details>
              )}
            </div>

            <div className="grid shrink-0 grid-cols-2 gap-3 lg:w-[320px]">
              <div className="rounded-2xl bg-white/10 p-4">
                <p className="text-xs uppercase tracking-wider text-white/40">
                  Verified compliance
                </p>
                <p className="mt-2 font-serif text-3xl">
                  {percent(
                    analysis?.readiness_score,
                  )}
                </p>
              </div>

              <div className="rounded-2xl bg-white/10 p-4">
                <p className="text-xs uppercase tracking-wider text-white/40">
                  Deadline
                </p>
                <p className="mt-2 text-sm font-semibold">
                  {formatDate(
                    opportunity.deadline_at,
                  )}
                </p>
              </div>
            </div>
          </div>

          <div className="mt-7 flex flex-wrap gap-2">
            {opportunity.status === "ready" && (
              <>
                <button
                  type="button"
                  disabled={updateStatus.isPending || !canManage}
                  onClick={() =>
                    updateStatus.mutate("pursuing")
                  }
                  className="cf-button cf-button-primary"
                >
                  Pursue opportunity
                </button>

                <button
                  type="button"
                  disabled={updateStatus.isPending || !canManage}
                  onClick={() =>
                    updateStatus.mutate("not_pursuing")
                  }
                  className="cf-button cf-button-secondary"
                >
                  Do not pursue
                </button>
              </>
            )}

            {opportunity.status === "pursuing" && (
              <button
                type="button"
                disabled={
                  !canManage || updateStatus.isPending ||
                  !opportunity.selected_team_id
                }
                onClick={() =>
                  updateStatus.mutate("submitted")
                }
                className="cf-button cf-button-primary"
              >
                <Send size={15} />
                Mark submitted
              </button>
            )}

            {opportunity.status === "submitted" && (
              <>
                <button
                  type="button"
                  disabled={updateStatus.isPending || !canManage}
                  onClick={() =>
                    updateStatus.mutate("won")
                  }
                  className="cf-button cf-button-primary"
                >
                  <Trophy size={15} />
                  Mark won
                </button>

                <button
                  type="button"
                  disabled={updateStatus.isPending || !canManage}
                  onClick={() =>
                    updateStatus.mutate("lost")
                  }
                  className="cf-button cf-button-secondary"
                >
                  <XCircle size={15} />
                  Mark lost
                </button>
              </>
            )}

            <button
              type="button"
              disabled={reanalyze.isPending || !canWrite}
              onClick={() => reanalyze.mutate(undefined)}
              className="cf-button cf-button-secondary"
            >
              <RefreshCw
                size={15}
                className={
                  reanalyze.isPending
                    ? "animate-spin"
                    : ""
                }
              />
              Re-analyze
            </button>
            {analysis && ["complete", "needs_review"].includes(analysis.status) && roles.length > 0 && (
                <button
                  type="button"
                  disabled={reanalyze.isPending || !canWrite}
                  onClick={() => reanalyze.mutate(analysis.version)}
                  className="cf-button cf-button-secondary"
                >
                  Refresh matching
                </button>
              )}
          </div>
        </div>

        <nav className="flex overflow-x-auto border-t border-white/10 px-5">
          {tabs.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() =>
                setTab(item.id)
              }
              className={`whitespace-nowrap border-b-2 px-4 py-4 text-sm font-semibold transition ${tab === item.id
                ? "border-ink text-ink"
                : "border-transparent text-white/50 hover:text-white"
                }`}
            >
              {item.label}
              {item.count != null && (
                <span className="ml-2 rounded-full bg-white/10 px-2 py-0.5 text-xs">
                  {item.count}
                </span>
              )}
            </button>
          ))}
        </nav>
      </section>

      {(reanalyze.error ||
        updateStatus.error ||
        saveDetails.error) && (
          <p className="mt-5 rounded-xl bg-red-50 p-4 text-sm text-red-700">
            {reanalyze.error?.message ??
              updateStatus.error?.message ??
              saveDetails.error?.message}
          </p>
        )}

      <div className="mt-6">
        {tab === "overview" && (
          <div className="grid gap-6 lg:grid-cols-[1fr_340px]">
            <section className="cf-panel">
              <h2 className="font-serif text-2xl">
                Opportunity assessment
              </h2>

              {analysisQuery.isLoading ? (
                <div className="mt-5 flex items-center gap-3 rounded-xl bg-amber-50 p-4 text-sm text-amber-700">
                  <LoaderCircle
                    size={17}
                    className="animate-spin"
                  />
                  Loading analysis…
                </div>
              ) : analysis?.status ===
                "failed" ? (
                <div className="mt-5 rounded-xl bg-red-50 p-4">
                  <p className="font-semibold text-red-800">
                    {analysis.error_message?.includes("providers failed") ||
                    analysis.error_message?.includes("AI providers")
                      ? "AI services temporarily unavailable"
                      : "Analysis failed"}
                  </p>
                  <p className="mt-2 text-sm text-red-700">
                    {analysis.error_message?.includes("providers failed") ||
                    analysis.error_message?.includes("AI providers")
                      ? "Your tender and uploaded sources are safe. The AI providers have reached their current limits or were unable to complete this document. Try re-analyzing when capacity is available; newly completed sections will be saved for recovery."
                      : analysis.error_message ||
                        "The requirement could not be analyzed."}
                  </p>
                  {(analysis.error_message?.includes("providers failed") ||
                    analysis.error_message?.includes("AI providers")) && (
                    <details className="mt-3 text-xs text-red-800/80">
                      <summary className="cursor-pointer font-medium">
                        Technical details
                      </summary>
                      <p className="mt-2">{analysis.error_message}</p>
                    </details>
                  )}
                </div>
              ) : analysis ? (
                <>
                  {analysis.status === "needs_review" && (
                    <div className="mt-5 rounded-xl border border-amber-200 bg-amber-50 p-4">
                      <p className="font-semibold text-amber-900">
                        Requirements need review
                      </p>
                      <p className="mt-2 text-sm leading-6 text-amber-800">
                        {analysis.error_message ||
                          "The source was read, but there is not enough explicit role and qualification information for reliable matching."}
                      </p>
                    </div>
                  )}
                  <div className="mt-6 grid gap-4 sm:grid-cols-3">
                    <ScoreRing
                      score={
                        analysis.readiness_score
                      }
                      label={analysis.analysis_diagnostics?.readiness ? "Verified compliance" : "Legacy role-fit estimate"}
                    />

                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <p className="text-xs font-medium tracking-wide text-slate-400">
                        Required roles
                      </p>
                      <p className="mt-4 font-serif text-4xl">
                        {roles.reduce(
                          (
                            total,
                            role,
                          ) =>
                            total +
                            role.quantity,
                          0,
                        )}
                      </p>
                      <p className="mt-2 text-sm text-slate-500">
                        {roles.length} role
                        definitions
                      </p>
                    </div>

                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <p className="text-xs font-medium tracking-wide text-slate-400">
                        Analysis model
                      </p>
                      <p className="mt-4 text-lg font-semibold">
                        {analysis.model_name ||
                          "Not recorded"}
                      </p>
                      <p className="mt-2 text-sm text-slate-500">
                        Completed{" "}
                        {formatDate(
                          analysis.completed_at,
                        )}
                      </p>
                    </div>
                  </div>

                  {analysis.analysis_diagnostics?.readiness && (() => {
                    const result = analysis.analysis_diagnostics.readiness;
                    return (
                      <div className="mt-5 rounded-xl border border-slate-200 p-4 text-sm">
                        <p className="font-semibold">Staffing and compliance</p>
                        <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-3">
                          <div className="rounded-lg bg-slate-50 p-3">
                            <p className="text-xs text-slate-500">Evidence-supported staffing</p>
                            <p className="mt-1 text-xl font-semibold">{result.filled_slots}/{result.required_slots}</p>
                          </div>
                          <div className="rounded-lg bg-slate-50 p-3">
                            <p className="text-xs text-slate-500">Fully verified positions</p>
                            <p className="mt-1 text-xl font-semibold">{result.verified_slots}/{result.required_slots}</p>
                          </div>
                          <div className="rounded-lg bg-slate-50 p-3">
                            <p className="text-xs text-slate-500">Assigned-role fit</p>
                            <p className="mt-1 text-xl font-semibold">{percent(result.best_team_role_fit)}</p>
                          </div>
                        </div>
                        {result.method !== "evidence_supported_staffing_v2" && (
                          <p className="mt-2 text-amber-800">Legacy staffing assessment. Refresh matching for vacancy-aware results.</p>
                        )}
                        <p className="mt-1 text-slate-600">
                          {result.verified_team_conditions}/{result.mandatory_team_conditions} mandatory team conditions verified
                          {result.best_team_role_fit != null &&
                            ` · Best team's average role fit: ${Math.round(result.best_team_role_fit)}%`}
                        </p>
                        <p className="mt-2 text-xs text-slate-500">
                          Readiness measures verified role slots and mandatory team conditions in the best available distinct-person team, not the average of independent candidate scores.
                          {!result.complete_team_found && " No full team was found in the retained candidate pool."}
                        </p>
                        {!!result.candidate_counts?.length && (
                          <details className="mt-3 border-t border-slate-100 pt-3">
                            <summary className="cursor-pointer font-medium">Candidate suitability by role</summary>
                            {result.candidate_counts.map((item, i) => (
                              <p key={i} className="mt-2 text-xs text-slate-600">
                                {item.role}: {item.qualified} qualified · {item.verification} verification needed ·{" "}
                                {item.partial} partial · {item.unsupported} unsupported
                              </p>
                            ))}
                          </details>
                        )}
                        {result.source_review_pending && (
                          <p className="mt-2 text-amber-800">
                            Readiness withheld: mandatory source requirements need verification.
                          </p>
                        )}
                      </div>
                    );
                  })()}
                  {analysis.analysis_diagnostics?.source && (() => {
                    const review = analysis.analysis_diagnostics.source;
                    return (
                      <details className="mt-4 rounded-xl border border-slate-200 p-4 text-sm">
                        <summary className="cursor-pointer font-medium">
                          Source verification · {review.verified} anchored requirements ·{" "}
                          {review.missing_excerpt + review.unsupported_excerpt} need review
                        </summary>
                        <p className="mt-2 text-xs text-slate-500">
                          Source excerpts and explicit numeric experience thresholds are checked;
                          a located quote does not prove full semantic correctness.
                          {review.merged_roles > 0 && ` ${review.merged_roles} source-supported duplicate roles merged.`}
                          {!!review.preferred_corrected && ` ${review.preferred_corrected} explicit preferences corrected.`}
                          {!!review.duplicate_requirements_removed && ` ${review.duplicate_requirements_removed} duplicate requirements removed without double-scoring.`}
                        </p>
                        {review.findings.length > 0 && (
                          <ul className="mt-3 list-disc space-y-1 pl-4 text-slate-600">
                            {review.findings.map((finding, i) => <li key={i}>{finding}</li>)}
                          </ul>
                        )}
                      </details>
                    );
                  })()}
                  {analysis.analysis_diagnostics?.performance && (() => {
                    const timing = analysis.analysis_diagnostics.performance;
                    return (
                      <details className="mt-4 rounded-xl border border-slate-200 p-4 text-sm">
                        <summary className="cursor-pointer font-medium">{timing.total_elapsed_seconds != null ? "Total analysis time" : "Matching time"} · {(timing.total_elapsed_seconds ?? timing.elapsed_seconds).toFixed(1)}s</summary>
                        <p className="mt-2 text-xs text-slate-500">Index refresh: {timing.index_seconds.toFixed(1)}s. {timing.total_elapsed_seconds != null ? `Includes queue time, extraction, retries and final team optimisation. Attempts: ${timing.attempts ?? 1}. Final extraction: ${(timing.extraction_seconds ?? 0).toFixed(1)}s${timing.extraction_reused ? " (reused)" : ""}.` : "Matching timings exclude extraction and final team optimisation."}</p>
                        {timing.roles.map((item, i) => (
                          <p key={i} className="mt-2 text-xs text-slate-600">
                            {item.role}{item.resumed ? " (resumed)" : ""}: evaluation {item.evaluation_seconds.toFixed(1)}s · retrieval {item.retrieval_seconds.toFixed(1)}s · database {item.persistence_seconds.toFixed(1)}s
                          </p>
                        ))}
                      </details>
                    );
                  })()}
                  {analysis.analysis_diagnostics?.retrieval && (() => {
                    const retrieval = analysis.analysis_diagnostics.retrieval;
                    const live = retrievalCoverageQuery.data;
                    return (
                      <details className="mt-4 rounded-xl border border-slate-200 p-4 text-sm">
                        <summary className="cursor-pointer font-medium">
                          Retrieval diagnostics · {retrieval.status.replaceAll("_", " ")}
                        </summary>
                        <p className="mt-2 text-xs text-slate-500">
                          Shadow mode: retrieval does not control candidate rankings.
                        </p>
                        {live?.coverage && (
                          <div className="mt-2 rounded-lg bg-slate-50 p-3">
                            <p className="font-medium">Live embedding coverage</p>
                            <p className="mt-1 text-slate-600">
                              {live.coverage.embedded_records}/{live.coverage.records} records ·{" "}
                              {live.coverage.embedded_people}/{live.coverage.people} indexed profiles
                            </p>
                            <div className="mt-2 h-2 overflow-hidden rounded-full bg-slate-200" aria-label="Embedding coverage">
                              <div className="h-full rounded-full bg-slate-700" style={{ width: `${100 * live.coverage.embedded_records / Math.max(1, live.coverage.records)}%` }} />
                            </div>
                            <p className="mt-1 text-xs text-slate-500">
                              {Math.max(0, live.coverage.records - live.coverage.embedded_records)} evidence records remaining.
                            </p>
                            <p className="mt-1 text-xs text-slate-500">
                              {live.independent_backfill ? "Independent backfill enabled. New evidence and exact-vector reuse continue during provider cooldowns." : "Independent provider backfill disabled."}
                            </p>
                          </div>
                        )}
                        {retrieval.embedding_readiness && (
                          <p className="mt-2 text-xs text-slate-500">
                            Embedding readiness: {retrieval.embedding_readiness.status.replaceAll("_", " ")}
                            {" · "}{retrieval.embedding_readiness.elapsed_seconds.toFixed(1)}s
                            {" · "}{retrieval.embedding_readiness.attempts} probe(s)
                          </p>
                        )}
                        {retrieval.coverage && (
                          <p className="mt-2 text-xs text-slate-500">
                            At analysis time: {retrieval.coverage.embedded_records}/{retrieval.coverage.records} records ·{" "}
                            {retrieval.coverage.embedded_people}/{retrieval.profiles} profiles with vectors.
                          </p>
                        )}
                        {retrieval.roles.some(role => role.benchmark) && (
                          <button
                            type="button"
                            className="mt-3 text-xs font-semibold underline text-slate-600"
                            onClick={() => {
                              const blob = new Blob([JSON.stringify({
                                analysis_id: analysis.id,
                                opportunity_id: analysis.opportunity_id,
                                review_instructions: "Independently review the source and consultant evidence. True = qualified/relevant; false = judged not qualified/relevant; null = unreviewed. Do not infer labels from engine rankings.",
                                review_labels: Object.fromEntries(
                                  retrieval.roles.filter(role => role.benchmark && role.role_id).map(role => [
                                    role.role_id!,
                                    Object.fromEntries([
                                      ...Object.values(role.benchmark!).flat(),
                                      ...(role.weight_trials ?? []).flatMap(trial => trial.ranking),
                                    ].map(id => [id, null])),
                                  ]),
                                ),
                                roles: retrieval.roles.filter(role => role.benchmark).map(role => ({
                                  role_id: role.role_id,
                                  role: role.role,
                                  benchmark: role.benchmark,
                                  weight_trials: role.weight_trials,
                                })),
                              }, null, 2)], { type: "application/json" });
                              const url = URL.createObjectURL(blob);
                              const anchor = document.createElement("a");
                              anchor.href = url;
                              anchor.download = "retrieval-review.json";
                              anchor.click();
                              setTimeout(() => URL.revokeObjectURL(url), 1000);
                            }}
                          >Export rankings and independent review template</button>
                        )}
                        <div className="mt-3 divide-y divide-slate-100">
                          {retrieval.roles.map((role, i) => (
                            <div key={i} className="py-2">
                              <p className="font-medium">{role.role}</p>
                              <p className="text-xs text-slate-500">
                                {role.mode} · {role.retained ?? "—"}/{role.baseline_top ?? "—"} baseline top candidates retained
                                {role.lexical_retained != null && ` · Lexical-only: ${role.lexical_retained}`}
                              </p>
                              {role.fusion && (
                                <p className="mt-1 text-xs text-slate-500">
                                  Coverage-weighted fusion · semantic-only retained {role.semantic_only_retained ?? "—"}/{role.baseline_top ?? "—"} · {(100 * (role.embedding_fraction ?? 0)).toFixed(1)}% evidence embedded
                                </p>
                              )}
                              {!!role.weight_trials?.length && (
                                <div className="mt-2 text-xs text-slate-500">
                                  <p>Shadow weight trials (baseline agreement only)</p>
                                  {role.weight_trials.map(trial => {
                                    const at25 = trial.shortlists.find(item => item.limit === 25);
                                    return <p key={trial.max_semantic_weight}>
                                      Max semantic weight {Math.round(trial.max_semantic_weight * 100)}%:
                                      {" "}{at25?.hybrid_retained ?? "—"}/{at25?.baseline ?? "—"} retained at 25.
                                    </p>;
                                  })}
                                </div>
                              )}
                              {!!role.shortlists?.length && (
                                <div className="mt-1 text-xs text-slate-500">
                                  {role.shortlists.map(row => (
                                    <p key={row.limit}>
                                      Top {row.limit}: hybrid {row.hybrid_retained}/{row.baseline}, lexical {row.lexical_retained}/{row.baseline}
                                      {row.eligible > 0 && ` · Verified candidates: ${row.hybrid_eligible}/${row.eligible} hybrid, ${row.lexical_eligible}/${row.eligible} lexical`}
                                    </p>
                                  ))}
                                  <p>Agreement with baseline only; no independent qualification labels.</p>
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      </details>
                    );
                  })()}
                  <div className="mt-7">
                    <h3 className="font-semibold">
                      AI-extracted summary
                    </h3>
                    <p className="mt-3 whitespace-pre-line text-sm leading-7 text-slate-600">
                      {analysis.extracted_summary ||
                        opportunity.description ||
                        "No summary was returned."}
                    </p>
                  </div>
                </>
              ) : (
                <div className="mt-5 rounded-xl bg-slate-50 p-5">
                  <p className="font-semibold">
                    No analysis yet
                  </p>
                  <p className="mt-2 text-sm leading-6 text-slate-500">
                    Add a source and run
                    analysis to generate
                    requirements, candidate
                    matches, teams and gaps.
                  </p>
                </div>
              )}
            </section>

            <aside className="space-y-5">
              <div className="cf-panel">
                <h3 className="font-serif text-xl">
                  Opportunity details
                </h3>

                <dl className="mt-5 space-y-4 text-sm">
                  <div>
                    <dt className="text-slate-400">
                      Client
                    </dt>
                    <dd className="mt-1 font-medium">
                      {opportunity.client_name ||
                        "Not identified"}
                    </dd>
                  </div>

                  <div>
                    <dt className="text-slate-400">
                      Reference
                    </dt>
                    <dd className="mt-1 font-medium">
                      {opportunity.reference_number ||
                        "Not identified"}
                    </dd>
                  </div>

                  <div>
                    <dt className="text-slate-400">
                      Deadline
                    </dt>
                    <dd className="mt-1 font-medium">
                      {formatDate(
                        opportunity.deadline_at,
                      )}
                    </dd>
                  </div>

                  <div>
                    <dt className="text-slate-400">
                      Source URL
                    </dt>
                    <dd className="mt-1 break-all font-medium">
                      {opportunity.source_url ? (
                        <a
                          href={
                            opportunity.source_url
                          }
                          target="_blank"
                          rel="noreferrer"
                          className="text-evergreen hover:underline"
                        >
                          Open original source
                        </a>
                      ) : (
                        "Not recorded"
                      )}
                    </dd>
                  </div>
                </dl>
              </div>

              <button
                type="button"
                onClick={() =>
                  setTab("roles")
                }
                className="flex w-full items-center justify-between rounded-2xl bg-evergreen p-5 text-left text-white"
              >
                <span>
                  <span className="block text-xs font-bold uppercase tracking-wider text-mint">
                    Next
                  </span>
                  <span className="mt-1 block font-semibold">
                    Review roles & ranked people
                  </span>
                </span>
                <ArrowRight size={19} />
              </button>
            </aside>
          </div>
        )}

        {tab === "roles" && (
          <>
            {rolesQuery.isLoading ? (
              <p className="rounded-2xl bg-white p-6 text-sm text-slate-500">
                Loading extracted roles…
              </p>
            ) : rolesQuery.error ? (
              <p className="rounded-xl bg-red-50 p-4 text-sm text-red-700">
                {rolesQuery.error.message}
              </p>
            ) : roles.length ? (
              <div className="grid gap-5">
                <label className="cf-field max-w-xl">
                  <span>Role to review</span>
                  <select className="cf-input" value={activeRole?.id ?? ""}
                    onChange={(event) => setSelectedRoleId(event.target.value)}>
                    {roles.map((role) => <option key={role.id} value={role.id}>
                      {role.title} / {role.quantity} required
                    </option>)}
                  </select>
                </label>
                {activeRole && <RoleWorkspace key={activeRole.id}
                  opportunityId={opportunityId} role={activeRole} />}
              </div>
            ) : (
              <EmptyState
                title="Roles could not be identified reliably"
                text="The source was read, but it did not provide enough explicit staffing information for reliable role matching. Add the TOR, RFP, staffing section, or other detailed requirement and re-analyze."
              />
            )}
          </>
        )}

        {tab === "teams" && (
          <RecommendedTeams
            opportunityId={
              opportunityId
            }
            selectedTeamId={
              opportunity.selected_team_id
            }
            analysisStatus={analysis?.status}
            rolesCount={roles.length}
            onReviewRole={(roleId) => {
              setSelectedRoleId(roleId);
              setTab("roles");
            }}
          />
        )}

        {tab === "gaps" && (
          <GapsPanel
            opportunityId={
              opportunityId
            }
            analysisStatus={analysis?.status}
            rolesCount={roles.length}
          />
        )}

        {tab === "management" && (
          <div className="grid gap-6 lg:grid-cols-[1fr_360px]">
            <section className="cf-panel">
              <div className="flex items-center justify-between gap-4">
                <div>
                  <h2 className="font-serif text-2xl">
                    Opportunity management
                  </h2>
                  <p className="mt-1 text-sm text-slate-500">
                    Maintain authoritative client details,
                    internal notes and outcome information.
                  </p>
                </div>

                {!editingDetails && canWrite && (
                  <button
                    type="button"
                    onClick={() => setEditingDetails(true)}
                    className="inline-flex items-center gap-2 rounded-xl border border-slate-200 px-4 py-2.5 text-sm font-semibold hover:bg-slate-50"
                  >
                    <Pencil size={15} />
                    Edit
                  </button>
                )}
              </div>

              {editingDetails ? (
                <div className="mt-6 grid gap-4">
                  <Field
                    label="Opportunity title"
                    value={detailsForm.title}
                    onChange={(event) =>
                      setDetailsForm((current) => ({
                        ...current,
                        title: event.target.value,
                      }))
                    }
                  />

                  <div className="grid gap-4 md:grid-cols-2">
                    <Field
                      label="Client / organization"
                      value={detailsForm.client_name}
                      onChange={(event) =>
                        setDetailsForm((current) => ({
                          ...current,
                          client_name:
                            event.target.value,
                        }))
                      }
                    />
                    <Field
                      label="Reference number"
                      value={detailsForm.reference_number}
                      onChange={(event) =>
                        setDetailsForm((current) => ({
                          ...current,
                          reference_number:
                            event.target.value,
                        }))
                      }
                    />
                  </div>

                  <div className="grid gap-4 md:grid-cols-2">
                    <Field
                      label="Deadline"
                      type="datetime-local"
                      value={detailsForm.deadline_at}
                      onChange={(event) =>
                        setDetailsForm((current) => ({
                          ...current,
                          deadline_at:
                            event.target.value,
                        }))
                      }
                    />
                    <Field
                      label="Source URL"
                      type="url"
                      value={detailsForm.source_url}
                      onChange={(event) =>
                        setDetailsForm((current) => ({
                          ...current,
                          source_url:
                            event.target.value,
                        }))
                      }
                    />
                  </div>

                  <TextArea
                    label="Description"
                    rows={5}
                    value={detailsForm.description}
                    onChange={(event) =>
                      setDetailsForm((current) => ({
                        ...current,
                        description:
                          event.target.value,
                      }))
                    }
                  />

                  <TextArea
                    label="Internal notes"
                    rows={5}
                    value={detailsForm.internal_notes}
                    onChange={(event) =>
                      setDetailsForm((current) => ({
                        ...current,
                        internal_notes:
                          event.target.value,
                      }))
                    }
                  />

                  <TextArea
                    label="Outcome notes"
                    rows={4}
                    value={detailsForm.outcome_notes}
                    onChange={(event) =>
                      setDetailsForm((current) => ({
                        ...current,
                        outcome_notes:
                          event.target.value,
                      }))
                    }
                  />

                  <div className="flex flex-wrap gap-2">
                    <Button
                      type="button"
                      disabled={saveDetails.isPending || !canWrite}
                      onClick={() =>
                        saveDetails.mutate()
                      }
                    >
                      <Save
                        size={15}
                        className="mr-2 inline"
                      />
                      Save details
                    </Button>
                    <Button
                      type="button"
                      secondary
                      disabled={saveDetails.isPending || !canWrite}
                      onClick={() =>
                        setEditingDetails(false)
                      }
                    >
                      Cancel
                    </Button>
                  </div>
                </div>
              ) : (
                <dl className="mt-6 grid gap-5 text-sm md:grid-cols-2">
                  <div>
                    <dt className="text-slate-400">
                      Client
                    </dt>
                    <dd className="mt-1 font-medium">
                      {opportunity.client_name ||
                        "Not recorded"}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-400">
                      Reference
                    </dt>
                    <dd className="mt-1 font-medium">
                      {opportunity.reference_number ||
                        "Not recorded"}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-400">
                      Decision
                    </dt>
                    <dd className="mt-1 font-medium">
                      {formatDate(
                        opportunity.decision_at,
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-400">
                      Submitted
                    </dt>
                    <dd className="mt-1 font-medium">
                      {formatDate(
                        opportunity.submitted_at,
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-400">
                      Outcome
                    </dt>
                    <dd className="mt-1 font-medium">
                      {formatDate(
                        opportunity.outcome_at,
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-400">
                      Selected team
                    </dt>
                    <dd className="mt-1 font-medium">
                      {opportunity.selected_team_id
                        ? "Team selected"
                        : "No team selected"}
                    </dd>
                  </div>
                  <div className="md:col-span-2">
                    <dt className="text-slate-400">
                      Internal notes
                    </dt>
                    <dd className="mt-2 whitespace-pre-line leading-6 text-slate-600">
                      {opportunity.internal_notes ||
                        "No internal notes"}
                    </dd>
                  </div>
                  <div className="md:col-span-2">
                    <dt className="text-slate-400">
                      Outcome notes
                    </dt>
                    <dd className="mt-2 whitespace-pre-line leading-6 text-slate-600">
                      {opportunity.outcome_notes ||
                        "No outcome notes"}
                    </dd>
                  </div>
                </dl>
              )}
            </section>

            <aside className="space-y-4">
              <div className="rounded-2xl border border-slate-200 bg-white p-5">
                <p className="text-xs font-medium tracking-wide text-slate-400">
                  Workflow
                </p>
                <div className="mt-4 space-y-3 text-sm">
                  <div className="flex items-center justify-between">
                    <span>Decision recorded</span>
                    <strong>
                      {opportunity.decision_at
                        ? "Yes"
                        : "No"}
                    </strong>
                  </div>
                  <div className="flex items-center justify-between">
                    <span>Team selected</span>
                    <strong>
                      {opportunity.selected_team_id
                        ? "Yes"
                        : "No"}
                    </strong>
                  </div>
                  <div className="flex items-center justify-between">
                    <span>Submitted</span>
                    <strong>
                      {opportunity.submitted_at
                        ? "Yes"
                        : "No"}
                    </strong>
                  </div>
                  <div className="flex items-center justify-between">
                    <span>Outcome recorded</span>
                    <strong>
                      {opportunity.outcome_at
                        ? "Yes"
                        : "No"}
                    </strong>
                  </div>
                </div>
              </div>

              {opportunity.status === "pursuing" &&
                !opportunity.selected_team_id && (
                  <div className="rounded-2xl border border-amber-200 bg-amber-50 p-5 text-sm text-amber-800">
                    Select a recommended team before marking
                    the opportunity submitted.
                  </div>
                )}
            </aside>
          </div>
        )}

        {tab === "sources" && (
          <div className="grid gap-6 lg:grid-cols-[1fr_340px]">
            <div className="space-y-6">
              <SourcesPanel opportunityId={opportunityId} />
              <IntakeForm
                compact
                opportunityId={
                  opportunityId
                }
                onComplete={() => {
                  queryClient.invalidateQueries({
                    queryKey: qk("opportunity-roles", opportunityId),
                  });
                  setTab(
                    "overview",
                  );
                }}
              />
            </div>

            <aside className="cf-panel">
              <Paperclip
                size={22}
                className="text-evergreen"
              />
              <h3 className="mt-4 font-serif text-xl">
                Source strategy
              </h3>
              <p className="mt-2 text-sm leading-6 text-slate-500">
                Add the original posting plus
                any detailed TOR, RFP or
                supporting requirement. Every
                re-analysis creates a new
                analysis version instead of
                destroying the previous one.
              </p>
            </aside>
          </div>
        )}
      </div>
    </div>
  );
}
