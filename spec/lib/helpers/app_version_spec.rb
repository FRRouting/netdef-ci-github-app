#  SPDX-License-Identifier: BSD-2-Clause
#
#  app_version_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

describe AppVersion do
  let(:git_status) { instance_double(Process::Status, success?: git_success) }
  let(:git_success) { true }
  let(:git_output) { "v1.4.0-3-gabc1234\n" }

  before do
    described_class.reset!
    allow(File).to receive(:file?).and_call_original
    allow(File).to receive(:file?).with(described_class::VERSION_FILE).and_return(file_exists)
    allow(File).to receive(:read).with(described_class::VERSION_FILE).and_return(file_content) if file_exists
    allow(Open3).to receive(:capture2e)
      .with('git', '-C', described_class::ROOT, 'describe', '--tags', '--always')
      .and_return([git_output, git_status])
  end

  after { described_class.reset! }

  describe '.current' do
    context 'when the deploy wrote the VERSION file' do
      let(:file_exists) { true }
      let(:file_content) { "v1.5.0\n" }

      it 'returns the tag from the file' do
        expect(described_class.current).to eq('v1.5.0')
      end

      it 'does not ask git' do
        described_class.current
        expect(Open3).not_to have_received(:capture2e)
      end
    end

    context 'when the VERSION file is empty' do
      let(:file_exists) { true }
      let(:file_content) { "\n" }

      it 'falls back to git describe' do
        expect(described_class.current).to eq('v1.4.0-3-gabc1234')
      end
    end

    context 'when there is no VERSION file' do
      let(:file_exists) { false }

      it 'returns git describe' do
        expect(described_class.current).to eq('v1.4.0-3-gabc1234')
      end

      it 'memoizes the value' do
        2.times { described_class.current }
        expect(Open3).to have_received(:capture2e).once
      end
    end

    context 'when git fails' do
      let(:file_exists) { false }
      let(:git_success) { false }

      it 'returns unknown' do
        expect(described_class.current).to eq('unknown')
      end
    end

    context 'when git is not installed' do
      let(:file_exists) { false }

      before { allow(Open3).to receive(:capture2e).and_raise(Errno::ENOENT) }

      it 'returns unknown' do
        expect(described_class.current).to eq('unknown')
      end
    end
  end
end
