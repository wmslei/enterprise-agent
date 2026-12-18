import { describe, expect, it } from "vitest";
import { URL_RE } from "./components/MessageView";

function extract(text: string): string[] {
  return text.match(new RegExp(URL_RE.source, "g")) ?? [];
}

describe("URL extraction", () => {
  it("keeps query parameters in the matched URL", () => {
    const text = "请点击链接完成绑定：http://127.0.0.1:8002/oauth/bind?state=abc123&redirect=%2F 完成绑定";
    expect(extract(text)).toEqual(["http://127.0.0.1:8002/oauth/bind?state=abc123&redirect=%2F"]);
  });

  it("stops at CJK punctuation and whitespace", () => {
    expect(extract("看这个 https://ex.com/a?b=1，然后呢 https://ex.com/c。完")).toEqual([
      "https://ex.com/a?b=1",
      "https://ex.com/c",
    ]);
  });

  it("keeps fragments and ports", () => {
    expect(extract("http://localhost:5173/x#sec")).toEqual(["http://localhost:5173/x#sec"]);
  });
});
