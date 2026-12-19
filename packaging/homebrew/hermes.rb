# Homebrew cask template, filled at release: the Release workflow sets `version`
# and `sha256` (the SHA-256 of Hermes-macOS.dmg as listed in SHA256SUMS) and
# attaches the filled hermes.rb to the release. The zero placeholder below
# never matches a real download, so an unfilled cask fails closed.
cask "hermes" do
  version "0.0.0"
  sha256 "0000000000000000000000000000000000000000000000000000000000000000"

  url "https://github.com/walidboulanouar/hermes/releases/download/v#{version}/Hermes-macOS.dmg",
      verified: "github.com/walidboulanouar/hermes/"
  name "Hermes"
  desc "Open-source voice and screen agent that clicks and types in your apps"
  homepage "https://hermes.run/"

  livecheck do
    url :url
    strategy :github_latest
  end

  depends_on arch: :arm64
  depends_on macos: ">= :sonoma"

  app "Hermes.app"

  zap trash: [
    "~/.config/hermes",
    "~/.hermes",
    "~/Library/Application Support/Hermes",
    "~/Library/Logs/Hermes",
    "~/Library/Preferences/ai.hermes.app.plist",
  ]

  caveats <<~EOS
    Hermes is not notarized yet. The first time you open it, macOS blocks it:
    open System Settings > Privacy & Security and click Open Anyway.
  EOS
end
