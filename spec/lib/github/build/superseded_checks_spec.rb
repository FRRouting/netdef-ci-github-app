#  SPDX-License-Identifier: BSD-2-Clause
#
#  superseded_checks_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

describe Github::Build::SupersededChecks do
  let(:github) { instance_double(Github::Check) }
  let(:pull_request) { create(:pull_request) }
  let(:plan) { pull_request.plans.last }
  let(:previous) { create(:check_suite, pull_request: pull_request, plan: plan) }
  let!(:build_stage) { create(:stage, :cancelled, check_suite: previous, name: 'Build') }
  let!(:tests_stage) { create(:stage, :cancelled, check_suite: previous, name: 'Basic Tests') }
  let(:newer) { create(:check_suite, pull_request: pull_request, plan: plan) }
  let(:in_progress_runs) do
    [{ id: 11, name: '[CI] Build' }, { id: 12, name: 'Ubuntu 24.04 amd64 Build' }]
  end
  let(:queued_runs) { [{ id: 13, name: '[CI] Basic Tests' }] }

  before do
    allow(Github::Check).to receive(:new).and_return(github)
    allow(github).to receive(:check_runs_for_ref)
      .with(pull_request.repository, previous.commit_sha_ref, status: 'in_progress')
      .and_return({ check_runs: in_progress_runs })
    allow(github).to receive(:check_runs_for_ref)
      .with(pull_request.repository, previous.commit_sha_ref, status: 'queued')
      .and_return({ check_runs: queued_runs })
    allow(github).to receive(:cancelled).and_return({ conclusion: 'cancelled' })
  end

  describe '#close' do
    subject(:close) { described_class.new(previous, newer).close }

    it 'cancels the open stage check runs of the old commit' do
      expect(close).to eq(2)

      expect(Github::Check).to have_received(:new).with(previous)
      expect(github).to have_received(:cancelled).with(11, hash_including(title: 'Build summary'))
      expect(github).to have_received(:cancelled).with(13, hash_including(title: 'Basic Tests summary'))
    end

    it 'links the execution that replaced it' do
      close

      expect(github).to have_received(:cancelled)
        .with(11, hash_including(summary: a_string_including(newer.bamboo_ci_ref)))
    end

    it 'leaves the check runs it did not create alone' do
      close

      expect(github).not_to have_received(:cancelled).with(12, anything)
    end

    it 'does not count a check run GitHub refused to complete' do
      allow(github).to receive(:cancelled).with(13, anything).and_return({})

      expect(close).to eq(1)
    end

    it 'goes on with the other check runs when one fails' do
      allow(github).to receive(:cancelled).with(11, anything).and_raise(Octokit::ServerError)

      expect(close).to eq(1)
      expect(github).to have_received(:cancelled).with(13, anything)
    end

    context 'when GitHub cannot be reached' do
      before { allow(Github::Check).to receive(:new).and_raise(StandardError, 'Github Authentication Failed') }

      it 'does not raise' do
        expect(close).to eq(0)
      end
    end

    context 'when there is no newer execution' do
      let(:newer) { nil }

      it 'does nothing' do
        expect(close).to eq(0)
        expect(Github::Check).not_to have_received(:new)
      end
    end

    context 'when the newer execution is on the same commit' do
      let(:newer) do
        create(:check_suite, pull_request: pull_request, plan: plan, commit_sha_ref: previous.commit_sha_ref)
      end

      it 'does not touch the checks, which may be the newer execution ones' do
        expect(close).to eq(0)
        expect(Github::Check).not_to have_received(:new)
      end
    end

    context 'when a later execution came back to the old commit' do
      before do
        newer
        create(:check_suite, pull_request: pull_request, plan: plan, commit_sha_ref: previous.commit_sha_ref)
      end

      it 'does not touch the checks' do
        expect(close).to eq(0)
      end
    end

    context 'when another pull request of the repository runs on the old commit' do
      before do
        other = create(:pull_request, repository: pull_request.repository)
        create(:check_suite, pull_request: other, plan: other.plans.last, commit_sha_ref: previous.commit_sha_ref,
                             created_at: 1.day.ago)
      end

      it 'does not touch the checks, which may be that execution ones' do
        expect(close).to eq(0)
        expect(Github::Check).not_to have_received(:new)
      end
    end

    context 'when a pull request of another repository uses the same commit' do
      before do
        other = create(:pull_request, repository: 'other/repo')
        create(:check_suite, pull_request: other, plan: other.plans.last, commit_sha_ref: previous.commit_sha_ref)
      end

      it 'still closes the checks' do
        expect(close).to eq(2)
      end
    end

    context 'when an earlier execution of the same pull request ran on the old commit' do
      before do
        create(:check_suite, pull_request: pull_request, plan: plan, commit_sha_ref: previous.commit_sha_ref,
                             id: previous.id - 1000)
      end

      it 'still closes the checks' do
        expect(close).to eq(2)
      end
    end

    it 'measures the GitHub calls' do
      allow(PrometheusMetrics::GITHUB_REQUESTS).to receive(:increment)
      allow(github).to receive(:cancelled).with(13, anything).and_raise(Octokit::ServerError)

      close

      expect(PrometheusMetrics::GITHUB_REQUESTS).to have_received(:increment)
        .with(labels: { operation: 'list_check_runs', status: 'success' }).twice
      expect(PrometheusMetrics::GITHUB_REQUESTS).to have_received(:increment)
        .with(labels: { operation: 'cancel_superseded_check', status: 'success' })
      expect(PrometheusMetrics::GITHUB_REQUESTS).to have_received(:increment)
        .with(labels: { operation: 'cancel_superseded_check', status: 'error' })
    end
  end

  describe '.sweep' do
    subject(:sweep) { described_class.sweep }

    before do
      previous
      newer
    end

    it 'closes the checks of the execution a recent one replaced' do
      expect(sweep).to eq(2)
    end

    context 'when the replaced execution is still open in the database' do
      before { build_stage.update(status: :in_progress) }

      it 'leaves it to the watchdog' do
        expect(sweep).to eq(0)
        expect(Github::Check).not_to have_received(:new)
      end
    end

    context 'when the newer execution is older than the window' do
      before { newer.update(created_at: 3.hours.ago) }

      it 'is not checked again' do
        expect(sweep).to eq(0)
      end
    end

    context 'when the newer execution never started in Bamboo' do
      before { newer.update(bamboo_ci_ref: nil) }

      it 'does nothing' do
        expect(sweep).to eq(0)
      end
    end

    context 'when the execution is the first of the pull request' do
      before { previous.update(created_at: 3.hours.ago, plan: create(:plan)) }

      it 'has nothing to close' do
        expect(sweep).to eq(0)
      end
    end
  end
end
