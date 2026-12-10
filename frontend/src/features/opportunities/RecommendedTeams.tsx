import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  AlertTriangle,
  BadgeCheck
} from "lucide-react";
import {
  Link
} from "react-router-dom";
import { useWorkspace } from "../../lib/workspace";

import {
  Button
} from "../../components/ui";
import {
  api
} from "../../lib/api";
import type {
  Opportunity,
  RecommendedTeam
} from "../../types";


import { StatusBadge } from "../../components/StatusBadge";
import { qk } from "../../lib/queryKeys";
import { EmptyState } from "./display";
import { staffingLabel } from "./staffing";
function teamComplianceState(
  team: RecommendedTeam,
): "satisfied" | "verification" | "gap" {
  if (team.mandatory_constraints_satisfied) {
    return "satisfied";
  }

  if (team.vacancies?.length || team.members.some(
    (member) => member.staffing_status === "partial" || member.staffing_status === "unsupported",
  )) return "gap";

  const explanation = (team.explanation ?? "").toLowerCase();
  if (
    explanation.includes("needs verification") ||
    explanation.includes("require verification")
  ) {
    return "verification";
  }

  return "gap";
}

export function RecommendedTeams({
  opportunityId,
  selectedTeamId,
  analysisStatus,
  rolesCount,
}: {
  opportunityId: string;
  selectedTeamId: string | null;
  analysisStatus: string | undefined;
  rolesCount: number;
}) {
  const { canManage } = useWorkspace();
  const queryClient = useQueryClient();

  const selectTeam = useMutation({
    mutationFn: (teamId: string) =>
      api<Opportunity>(
        `/opportunities/${opportunityId}/teams/${teamId}/select`,
        { method: "POST" },
      ),
    onSuccess: (opportunity) => {
      queryClient.setQueryData(
        qk("opportunity", opportunityId),
        opportunity,
      );
      queryClient.invalidateQueries({
        queryKey: qk("opportunity-teams", opportunityId),
      });
      queryClient.invalidateQueries({
        queryKey: qk("opportunities"),
      });
    },
  });

  const query = useQuery({
    queryKey: qk("opportunity-teams", opportunityId),
    queryFn: () =>
      api<RecommendedTeam[]>(
        `/opportunities/${opportunityId}/teams`,
      ),
    enabled: analysisStatus === "complete" && rolesCount > 0,
  });

  if (analysisStatus !== "complete" || rolesCount === 0) {
    return (
      <EmptyState
        title="Team recommendation not yet assessable"
        text="Capability Flow needs confirmed role requirements before it can construct and rank an internal team."
      />
    );
  }

  if (query.isLoading) {
    return (
      <p className="rounded-2xl bg-white p-6 text-sm text-slate-500">
        Loading recommended teams…
      </p>
    );
  }

  if (query.error) {
    return (
      <p className="rounded-xl bg-red-50 p-4 text-sm text-red-700">
        {query.error.message}
      </p>
    );
  }

  if (!query.data?.length) {
    return (
      <EmptyState
        title="No evidence-supported staffing plan available"
        text="No suitable combination could be established from the current records. Review individual partial matches and capability gaps, or recruit additional specialists."
      />
    );
  }

  return (
    <div className="grid gap-5">
      {query.data.map(
        (team, index) => (
          <article
            key={team.id}
            className={`rounded-3xl border bg-white p-6 ${index === 0
              ? "border-evergreen/30 shadow-soft"
              : "border-slate-200"
              }`}
          >
            <div className="flex flex-col justify-between gap-5 md:flex-row md:items-start">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="font-serif text-2xl">
                    {team.mandatory_constraints_satisfied ? team.name : `Potential team ${index + 1}`}
                  </h3>

                  {index === 0 && (
                    <span className="rounded-full bg-mint px-2.5 py-1 text-xs font-semibold text-evergreen">
                      {team.mandatory_constraints_satisfied
                        ? "Best team"
                        : "Best available"}
                    </span>
                  )}

                  {team.mandatory_constraints_satisfied ? (
                    <StatusBadge value={team.status} />
                  ) : (
                    <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs text-slate-600">
                      Planning only
                    </span>
                  )}
                </div>

                <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-500">
                  {team.explanation ||
                    "Recommended from the strongest non-conflicting internal assignments."}
                </p>
              </div>

              <div className="text-right">
                <p className="font-serif text-4xl text-evergreen">
                  {Math.round(
                    team.score,
                  )}
                  %
                </p>
                <p className="text-xs text-slate-400">
                  average assigned-role fit
                </p>
              </div>
            </div>

            <div className="mt-6 grid gap-3 md:grid-cols-2">
              {team.members.map(
                (member) => (
                  <Link
                    key={member.id}
                    to={`/people/${member.person_id}`}
                    className="cf-record hover:border-evergreen/30 hover:bg-slate-50"
                  >
                    <p className="text-xs font-bold uppercase tracking-wider text-evergreen">
                      {member.role_title ??
                        "Assigned role"}
                    </p>
                    <p className="mt-2 font-semibold">
                      {member.person_name ??
                        "Unnamed person"}
                    </p>
                    <p className="mt-1 text-sm text-slate-500">
                      {Math.round(member.assignment_score)}% role match ·{" "}
                      {staffingLabel(member.staffing_status)}
                    </p>
                    {!!member.mandatory_findings?.length && (
                      <ul className="mt-2 list-disc space-y-1 pl-4 text-xs text-slate-600">
                        {member.mandatory_findings.map((finding, i) => (
                          <li key={i}>{finding.label} — {finding.status.replaceAll("_", " ")}
                            {finding.explanation && `: ${finding.explanation}`}
                          </li>
                        ))}
                      </ul>
                    )}
                  </Link>
                ),
              )}
              {team.vacancies?.map((vacancy) => (
                <div key={vacancy.role_id} className="rounded-xl border border-dashed border-slate-300 p-4">
                  <p className="text-xs font-semibold uppercase text-slate-500">{vacancy.role_title}</p>
                  <p className="mt-2 font-semibold">Vacant · {vacancy.quantity} needed</p>
                  <p className="mt-1 text-xs text-slate-500">
                    Review partial candidates or obtain a suitably qualified specialist.
                  </p>
                </div>
              ))}
            </div>
            {team.required_slots != null && (
              <p className="mt-4 text-sm text-slate-600">
                {team.members.length}/{team.required_slots} positions assigned
              </p>
            )}

            <div className="mt-5 flex flex-wrap items-center gap-3">
              <Button
                type="button"
                secondary={team.id !== selectedTeamId}
                disabled={
                  !canManage || selectTeam.isPending ||
                  team.id === selectedTeamId
                }
                onClick={() => selectTeam.mutate(team.id)}
              >
                {team.id === selectedTeamId
                  ? "Selected team"
                  : team.mandatory_constraints_satisfied ? "Select this team" : "Save planning option"}
              </Button>

              {team.id === selectedTeamId && (
                <span className="inline-flex items-center gap-2 rounded-full bg-emerald-50 px-3 py-2 text-xs font-semibold text-emerald-700">
                  <BadgeCheck size={15} />
                  Management selection
                </span>
              )}
            </div>

            {selectTeam.error && (
              <p className="mt-3 rounded-xl bg-red-50 p-3 text-sm text-red-700">
                {selectTeam.error.message}
              </p>
            )}

            <div className="mt-5 flex items-center gap-2 text-sm">
              {teamComplianceState(team) === "satisfied" ? (
                <>
                  <BadgeCheck
                    size={17}
                    className="text-emerald-600"
                  />
                  <span className="font-semibold text-emerald-700">
                    Mandatory requirements confirmed
                  </span>
                </>
              ) : teamComplianceState(team) === "verification" ? (
                <>
                  <AlertTriangle
                    size={17}
                    className="text-amber-600"
                  />
                  <span className="font-semibold text-amber-700">
                    Mandatory evidence needs verification
                  </span>
                </>
              ) : (
                <>
                  <AlertTriangle
                    size={17}
                    className="text-red-600"
                  />
                  <span className="font-semibold text-red-700">
                    Staffing or mandatory requirements not established
                  </span>
                </>
              )}
            </div>
          </article>
        ),
      )}
    </div>
  );
}
