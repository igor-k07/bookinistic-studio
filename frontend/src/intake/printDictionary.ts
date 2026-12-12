import { useEffect, useState } from "react";
import { message, readPrintOptions } from "./draft";
import type { PrintChoice } from "./draftStorage";

type Target = { itemId: string; accountId: number };

export function usePrintDictionary(
  target: Target | null, formKey: string, attributeId: number, hasChoice: boolean,
  prepareDraft: (() => Promise<void>) | undefined,
) {
  const [request, setRequest] = useState<{ formKey: string; attempt: number }>();
  const [prepareError, setPrepareError] = useState<{ formKey: string; error: string }>();
  const [result, setResult] = useState<{
    target: Target; attempt: number; options?: PrintChoice[]; error?: string;
  }>();
  const attempt = request?.formKey === formKey ? request.attempt : 0;
  const wanted = hasChoice || attempt > 0;
  const current = result?.target === target && result.attempt === attempt ? result : undefined;

  useEffect(() => {
    if (!target || !wanted) return;
    let ignore = false;
    void readPrintOptions(target.itemId, target.accountId, attributeId).then(
      (options) => { if (!ignore) setResult({ target, attempt, options }); },
      (error: unknown) => { if (!ignore) setResult({ target, attempt, error: message(error) }); },
    );
    return () => { ignore = true; };
  }, [target, wanted, attributeId, attempt]);

  function open() {
    setRequest({ formKey, attempt: attempt + 1 });
    setPrepareError(undefined);
    if (prepareDraft) {
      void prepareDraft().catch((error: unknown) => setPrepareError({ formKey, error: message(error) }));
    }
  }

  const error = current?.error ?? (prepareError?.formKey === formKey && !target ? prepareError.error : "");
  return { options: current?.options, loading: wanted && !current && !error, error, open };
}
