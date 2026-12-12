import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fixDoctorCheck, type DoctorFixMode, type DoctorFixResult } from "../../lib/api";
import { normalizeProjectPathKey } from "../../lib/project-path";

type UseDoctorFixControllerParams = {
  endpoint: string;
  projectPath: string;
  onRefresh: (result: DoctorFixResult) => Promise<void>;
  onMessage: (message: string, tone: "ok" | "warn" | "danger") => void;
  onError: (message: string, checkId?: string) => void;
};

export function useDoctorFixController({
  endpoint,
  projectPath,
  onRefresh,
  onMessage,
  onError,
}: UseDoctorFixControllerParams) {
  const { t } = useTranslation();
  const [fixingCheckId, setFixingCheckId] = useState("");
  const [lastFixResult, setLastFixResult] = useState<DoctorFixResult | null>(null);

  const projectKey = normalizeProjectPathKey(projectPath);
  const generation = useRef(0);
  useLayoutEffect(() => {
    setFixingCheckId("");
    setLastFixResult(null);
    return () => { generation.current++; };
  }, [endpoint, projectKey]);

  const fixCheck = useCallback(async (checkId: string, mode: DoctorFixMode = "safe") => {
    if (fixingCheckId) {
      return;
    }
    const started = generation.current;
    setFixingCheckId(checkId);
    setLastFixResult(null);
    onMessage("", "ok");
    onError("", checkId);
    try {
      const result = await fixDoctorCheck(endpoint, checkId, {
        mode,
        projectPath,
      });
      if (started !== generation.current) return;
      setLastFixResult(result);
      await onRefresh(result);
      if (started !== generation.current) return;
      const tone = doctorFixTone(result.status);
      onMessage(t(`doctor.fixStatus.${result.status}`, { defaultValue: result.status }), tone);
    } catch (cause) {
      if (started !== generation.current) return;
      onError(cause instanceof Error ? cause.message : String(cause), checkId);
    } finally {
      if (started === generation.current) setFixingCheckId("");
    }
  }, [endpoint, fixingCheckId, onError, onMessage, onRefresh, projectPath, t]);

  return { fixingCheckId, lastFixResult, fixCheck };
}

function doctorFixTone(status: string): "ok" | "warn" | "danger" {
  if (status === "healthy" || status === "repaired") {
    return "ok";
  }
  return status === "failed" ? "danger" : "warn";
}
