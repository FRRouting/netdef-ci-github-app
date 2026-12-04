#  SPDX-License-Identifier: BSD-2-Clause
#
#  pr_bamboo_sync_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require_relative '../../workers/pr_bamboo_sync'

describe PrBambooSync do
  let(:sync) { described_class.new }
  let(:github) { instance_double(Github::Check) }
  let(:octokit) { double }
  let(:sha) { 'a' * 40 }
  let(:repo) { 'Unit/Test' }
  let(:pr_object) { { number: 24_358, head: { sha: sha }, updated_at: 3.hours.ago } }
  let(:pull_request) { create(:pull_request, github_pr_id: 24_358, repository: repo) }
  let!(:check_suite) do
    create(:check_suite, pull_request: pull_request, commit_sha_ref: sha, bamboo_ci_ref: 'PLAN-1')
  end
  let(:bamboo_status) { { 'finished' => false, 'currentStage' => 'Build', 'http-status' => 200 } }

  before do
    allow(GithubLogger.instance).to receive(:create).and_return(Logger.new(File::NULL))
    allow(sync).to receive(:puts)
    allow(Github::Check).to receive(:new).and_return(github)
    allow(github).to receive(:app).and_return(octokit)
    allow(octokit).to receive(:pull_requests).and_return([pr_object, pr_object.merge(updated_at: 1.hour.ago)])
    allow(github).to receive(:check_runs_for_ref).and_return({ check_runs: [{ id: 1 }] })
    allow(sync).to receive(:get_request_with_status).and_return(bamboo_status)
  end

  describe '#perform' do
    context 'when the Bamboo build is still running' do
      it 'reads the head SHA of each PR in the window and leaves the suite alone' do
        allow(Github::PlanExecution::Finished).to receive(:new)

        sync.perform

        expect(github).to have_received(:check_runs_for_ref).with(repo, sha, status: 'in_progress')
        expect(Github::PlanExecution::Finished).not_to have_received(:new)
      end
    end

    context 'when Bamboo no longer builds it (404) but GitHub still shows active runs' do
      let(:bamboo_status) { { 'message' => 'Result PLAN-1 not building.', 'status-code' => 404, 'http-status' => 404 } }
      let(:finished) { instance_double(Github::PlanExecution::Finished, finished: true) }

      it 'synchronizes the stale check suite without forcing it as hanged' do
        allow(Github::PlanExecution::Finished).to receive(:new).and_return(finished)

        sync.perform

        expect(Github::PlanExecution::Finished).to have_received(:new).with({ 'bamboo_ref' => 'PLAN-1' })
        expect(finished).to have_received(:finished)
      end

      it 'logs and continues when the synchronization raises' do
        allow(Github::PlanExecution::Finished).to receive(:new).and_raise(StandardError, 'boom')

        expect { sync.perform }.not_to raise_error
      end
    end

    context 'when the check suite still has a stage running in the database' do
      before { create(:stage, :in_progress, check_suite: check_suite) }

      it 'reports the suite as running in the database' do
        sync.perform

        expect(sync).to have_received(:puts).with(a_string_including('DB: running')).at_least(:once)
      end
    end

    context 'when the build runs past twice its average duration, in its Final stage' do
      let(:bamboo_status) do
        { 'finished' => false, 'currentStage' => 'Final', 'progress' => { 'percentageCompleted' => 2.5 },
          'http-status' => 200 }
      end

      it 'leaves the suite alone' do
        allow(Github::PlanExecution::Finished).to receive(:new)

        sync.perform

        expect(Github::PlanExecution::Finished).not_to have_received(:new)
      end
    end

    [401, 403, 500, 502].each do |code|
      context "when Bamboo answers HTTP #{code}" do
        let(:bamboo_status) { { 'message' => 'error', 'status-code' => code, 'http-status' => code } }

        it 'reports the reference for manual review and does not synchronize it' do
          allow(Github::PlanExecution::Finished).to receive(:new)

          sync.perform

          expect(Github::PlanExecution::Finished).not_to have_received(:new)
          expect(sync).to have_received(:puts).with('  => PR #24358 (Unit/Test) PLAN-1')
        end
      end
    end

    context 'when Bamboo cannot be reached' do
      it 'reports the reference for manual review' do
        allow(sync).to receive(:get_request_with_status).and_raise(StandardError, 'timeout')

        sync.perform

        expect(sync).to have_received(:puts).with('  => PR #24358 (Unit/Test) PLAN-1')
      end
    end

    context 'when Bamboo answers something that is not a JSON object' do
      let(:bamboo_status) { nil }

      it 'reports the reference for manual review' do
        sync.perform

        expect(sync).to have_received(:puts).with('  => PR #24358 (Unit/Test) PLAN-1')
      end
    end

    context 'when GitHub has no active check run for the PR head' do
      it 'does not query Bamboo' do
        allow(github).to receive(:check_runs_for_ref).and_return({ check_runs: [] })

        sync.perform

        expect(sync).not_to have_received(:get_request_with_status)
      end
    end

    context 'when GitHub fails while listing the check runs' do
      it 'does not query Bamboo' do
        allow(github).to receive(:check_runs_for_ref).and_raise(StandardError, 'rate limited')

        sync.perform

        expect(sync).not_to have_received(:get_request_with_status)
      end
    end

    context 'when GitHub fails while listing the pull requests' do
      it 'skips the repository' do
        allow(octokit).to receive(:pull_requests).and_raise(StandardError, 'rate limited')

        sync.perform

        expect(github).not_to have_received(:check_runs_for_ref)
      end
    end

    context 'when the GitHub client cannot be built' do
      it 'skips the repository' do
        allow(Github::Check).to receive(:new).and_raise(StandardError, 'bad key')

        sync.perform

        expect(octokit).not_to have_received(:pull_requests)
      end
    end
  end

  describe '#classify' do
    it 'treats 200 as a build still running' do
      expect(sync.send(:classify, { 'http-status' => 200 })).to eq(:ok_running)
    end

    it 'treats 404 as a build no longer running' do
      expect(sync.send(:classify, { 'http-status' => 404 })).to eq(:stale)
    end

    it 'treats an answer without HTTP status as unreachable' do
      expect(sync.send(:classify, { 'message' => 'not running' })).to eq(:unreachable)
    end
  end
end
